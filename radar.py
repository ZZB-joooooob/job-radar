#!/usr/bin/env python3
"""job-radar: a once-a-day check of target companies' own career sites for
US analog / mixed-signal / PMIC IC design roles.

How it behaves
- Uses each company's public job-search endpoint (Workday, Greenhouse, Lever,
  Oracle Recruiting Cloud) or, for Apple, the job data embedded in its public pages.
- Reads robots.txt before touching a site and skips anything it disallows.
- Identifies itself with a plain User-Agent and pauses between requests.
- When a site answers with a browser check ("Security Check"), it stops asking that
  site for the day and marks the company needs_browser. It never tries to pass the check.
- Writes its results to data/ so the daily triage step can read them:
    open_jobs.json    every matching posting that is open today
    new_jobs.json     postings first seen today (all of them on the very first run)
    closed_jobs.json  postings that were open before and disappeared today
    seen.json         memory of every posting ever matched
    health.json       per-company status of today's run
    wide_jobs.json    a second, wider list: RF, validation, characterization, test,
                      product and applications roles in Texas and Southern California
    summary.md        short human-readable report

Usage
    python radar.py                 # full run, writes data/
    python radar.py --only NVIDIA   # one company, prints results, writes nothing
"""
from __future__ import annotations

import argparse
import datetime as dt
import html
import json
import re
import sys
import time
import urllib.parse
import urllib.robotparser
from pathlib import Path
from zoneinfo import ZoneInfo

import requests
import yaml

ROOT = Path(__file__).resolve().parent
DATA = ROOT / "data"
UA = "job-radar/1.0 (personal job search; runs once a day)"
UA_TOKEN = "job-radar"
PAUSE = 0.7          # seconds between requests to the same host
WORKDAY_PAUSE = 2.5  # seconds between any two Workday requests, whichever the company
WORKDAY_GAP = 20     # seconds of rest before each Workday company
RETRY_ROUND_WAIT = 120  # seconds to wait before retrying the companies that failed
TIMEOUT = 30
PAGE = 20            # Workday's maximum page size
DESC_LIMIT = 8000    # characters of job description kept per posting

DEFAULT_TERMS = [
    "analog", "mixed signal", "PMIC", "power management", "circuit design",
    "IC design", "data converter", "new college grad", "university graduate",
    "early career",
]

# ---------------------------------------------------------------- filters

TITLE_INCLUDE = re.compile(
    r"analog|mixed[\s-]*signal|\bams\b|\ba/ms\b|pmic|power management|power ic|"
    r"\bpower\b.*\bdesign|circuit|\bic design|\bic designer|silicon design|"
    r"converter|\badc\b|\bdac\b|\bpll\b|serdes|clock|\bldo\b|regulator|dc[\s-]?dc|"
    r"bandgap|hardware engineer|r&d engineer|design engineer|asic design|"
    r"electrical engineer",
    re.I,
)
TITLE_EXCLUDE = re.compile(
    r"\bsenior\b|\bsr\b|principal|\blead\b|director|manager|\bmgr\b|fellow|"
    r"architect|\bintern\b|internship|\bco-?op\b|technician|\bsales\b|marketing|"
    r"finance|recruit|verification|validation|\bdv\b|physical design|\brtl\b|"
    r"digital|layout|\bdft\b|\btest\b|product engineer|applications? engineer|"
    r"\bfield\b|firmware|software|\bcad\b|methodology|packag|\bprocess\b|yield|"
    r"reliability|quality|failure analysis|\bpcb\b|\bboard\b|mechanical|thermal|"
    r"manufactur|facilit|supply chain|technical writer|\bsram\b|\brom\b|\bcpu\b|"
    r"standard cell|std[\s-]?cell|synthesis|\bsta\b|static timing|model(?:l)?ing|"
    r"platform|principle|register file|\bcache\b",
    re.I,
)
STRONG_TITLE = re.compile(
    r"analog|mixed[\s-]*signal|\bams\b|pmic|power management|data converter|"
    r"\badc\b|\bpll\b|serdes|\bldo\b|regulator|dc[\s-]?dc|bandgap",
    re.I,
)
# The wider track: roles next to IC design, kept only in Texas and Southern California.
WIDE_TERMS = ["RF", "validation engineer", "characterization", "test engineer",
              "product engineer", "applications engineer"]
WIDE_INCLUDE = re.compile(
    r"\brf(?:ic|fe)?\b|radio freq|mm-?wave|millimeter|microwave|antenna|electromagnetic|"
    r"analog|mixed[\s-]*signal|\bams\b|validation|characteri[sz]ation|post[\s-]?silicon|"
    r"silicon (?:bring|debug|eval)|\btest (?:development )?engineer|\bproduct (?:test )?engineer|"
    r"\bapplications? engineer|\bsystems? engineer|failure analysis",
    re.I,
)
WIDE_EXCLUDE = re.compile(
    r"\bsenior\b|\bsr\b|principal|\blead\b|director|manager|\bmgr\b|fellow|architect|"
    r"\bintern\b|internship|\bco-?op\b|technician|\bsales\b|marketing|software|firmware|"
    r"mechanical|thermal|facilit|supply chain|\bprocess\b|equipment|information technology|"
    r"\bfab\b|data cent(?:er|re)|operator|layout|\bcad\b|supervisor|battery|camera|acoustic|\bsap\b|network",
    re.I,
)
WIDE_CHIP_RE = re.compile(   # the posting has to be about chips or RF hardware
    r"\brf\b|rfic|s-parameter|spectrum analy[sz]er|network analy[sz]er|noise figure|"
    r"semiconductor|integrated circuit|silicon|\bate\b|wafer|mixed[\s-]signal|\banalog\b",
    re.I,
)
TX_SOCAL_RE = re.compile(
    r"\btexas\b|,\s*tx\b|\btx\b|austin|dallas|richardson|\bplano\b|\ballen, t|houston|"
    r"san diego|irvine|carlsbad|orange county|los angeles|newport beach|aliso viejo|"
    r"san marcos|culver city|el segundo|torrance|thousand oaks|camarillo|westlake village",
    re.I,
)
ANALOG_TERMS = [
    ("analog", r"\banalog\b"), ("mixed-signal", r"mixed[\s-]signal"),
    ("transistor-level", r"transistor[\s-]level"), ("LDO", r"\bldos?\b"),
    ("bandgap", r"band[\s-]?gaps?"), ("ADC", r"\badcs?\b"), ("DAC", r"\bdacs?\b"),
    ("PLL", r"\bplls?\b"), ("op-amp", r"\bop[\s-]?amps?\b|operational amplifier"),
    ("comparator", r"\bcomparators?\b"), ("Spectre", r"\bspectre\b"),
    ("Virtuoso", r"\bvirtuoso\b"), ("HSPICE", r"\bhspice\b"),
    ("power management", r"power management|\bpmics?\b"),
    ("DC-DC", r"\bdc[\s/-]?dc\b|\bbuck\b|\bboost\b"),
    ("switched-capacitor", r"switched[\s-]cap(?:acitor)?s?\b"),
    ("sigma-delta", r"sigma[\s-]delta|delta[\s-]sigma"), ("SerDes", r"\bserdes\b"),
    ("data converter", r"data converters?"), ("regulator", r"voltage regulators?"),
    ("tapeout", r"tape[\s-]?outs?"), ("bring-up", r"bring[\s-]?up|post[\s-]silicon"),
    ("VCO", r"\bvcos?\b"), ("LNA", r"\blnas?\b"), ("charge pump", r"charge pumps?"),
]
ANALOG_RE = [(name, re.compile(p, re.I)) for name, p in ANALOG_TERMS]

NCG_RE = re.compile(
    r"new college grad|new grad|university grad|recent(?:ly)? grad|early[\s-]career|"
    r"entry[\s-]level|0\s*(?:-|–|to)\s*[1-3]\+?\s*years|no (?:prior )?experience",
    re.I,
)
YEARS_RE = re.compile(  # "6+ years of mixed-signal and analog design experience"
    r"(\d{1,2})\s*\+?\s*(?:or more\s+)?years?['’]?\s+(?:of\s+)?"
    r"(?:[A-Za-z/&,-]+\s+){0,6}?(?:experience|exp\b)",
    re.I,
)
FLAG_RE = {
    "no_sponsorship": re.compile(
        r"(?:not|unable to|will not|cannot|can't|won't|does not|do not)\s+(?:\w+\s+){0,4}"
        r"sponsor|without (?:the need for )?(?:current or future )?(?:visa )?sponsorship|"
        r"no (?:visa )?sponsorship|sponsorship is not (?:available|offered)",
        re.I,
    ),
    "us_citizen_only": re.compile(
        r"u\.?s\.?\s+citizen(?:ship)?\s+(?:is\s+)?(?:required|only)|"
        r"must be (?:a\s+)?u\.?s\.?\s+citizen|requires?\s+u\.?s\.?\s+citizenship",
        re.I,
    ),
    "us_person_or_pr": re.compile(
        r"u\.?s\.?\s+person|permanent resident|green card", re.I),
    "clearance": re.compile(
        r"security clearance|secret clearance|clearance (?:is\s+)?required|ts/sci|"
        r"active clearance",
        re.I,
    ),
    "export_control": re.compile(
        r"export control|export license|\bitar\b|deemed export", re.I),
}

US_STATES = set(
    "AL AK AZ AR CA CO CT DE FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN MS MO MT "
    "NE NV NH NJ NM NY NC ND OH OK OR PA RI SC SD TN TX UT VT VA WA WV WI WY DC".split()
)
STATE_NAMES = [
    "alabama", "alaska", "arizona", "arkansas", "california", "colorado",
    "connecticut", "delaware", "florida", "hawaii", "idaho", "illinois", "indiana",
    "iowa", "kansas", "kentucky", "louisiana", "maine", "maryland", "massachusetts",
    "michigan", "minnesota", "mississippi", "missouri", "montana", "nebraska",
    "nevada", "new hampshire", "new jersey", "new mexico", "new york",
    "north carolina", "north dakota", "ohio", "oklahoma", "oregon", "pennsylvania",
    "rhode island", "south carolina", "south dakota", "tennessee", "texas", "utah",
    "vermont", "virginia", "washington", "west virginia", "wisconsin", "wyoming",
]
US_RE = re.compile(r"\b(?:usa|united states|u\.s\.a?\.?)(?![a-z])|^\s*us\b", re.I)
NON_US_RE = re.compile(
    r"\b(?:canada|india|china|taiwan|japan|korea|germany|united kingdom|england|"
    r"scotland|wales|ireland|israel|singapore|malaysia|philippines|vietnam|france|"
    r"netherlands|spain|italy|poland|romania|turkey|türkiye|mexico|brazil|austria|"
    r"switzerland|denmark|sweden|finland|norway|belgium|czech|hungary|armenia|"
    r"egypt|thailand|australia|bengaluru|bangalore|hyderabad|noida|pune|chennai|"
    r"shanghai|beijing|shenzhen|hsinchu|taipei|tokyo|seoul|munich|dublin|"
    r"limerick|cork|edinburgh|penang|kuala lumpur|manila|ottawa|toronto|"
    r"vancouver|haifa|tel aviv|herzliya|hong kong|cairo|istanbul|yerevan)\b",
    re.I,
)


def title_passes(title: str) -> bool:
    return bool(TITLE_INCLUDE.search(title)) and not TITLE_EXCLUDE.search(title)


def wide_passes(title: str, locations: list[str]) -> bool:
    return bool(WIDE_INCLUDE.search(title)) and not WIDE_EXCLUDE.search(title) and any(
        TX_SOCAL_RE.search(loc or "") for loc in locations)


def is_us(locations: list[str], country: str = "") -> bool | None:
    """True / False when the location is clearly (non-)US, None when unclear."""
    if country:
        return bool(re.fullmatch(r"\s*united states(?: of america)?\s*", country, re.I))
    text = " ; ".join(loc for loc in locations if loc)
    if not text:
        return None
    if US_RE.search(text):
        return True
    # "San Diego, CA" counts; Workday's "CA-ON - Ottawa" (Canada-Ontario) does not
    for m in re.finditer(r",\s*([A-Z]{2})\b(?!\s*-\s*[A-Z]{2}\b)", text):
        if m.group(1) in US_STATES:
            return True
    low = text.lower()
    if any(re.search(rf"\b{re.escape(name)}\b", low) for name in STATE_NAMES):
        return True
    if NON_US_RE.search(text):
        return False
    return None


def html_to_text(s: str) -> str:
    if not s:
        return ""
    s = re.sub(r"(?i)<\s*br\s*/?>", "\n", s)
    s = re.sub(r"(?i)</\s*(?:p|div|h\d|li|ul|ol|tr)\s*>", "\n", s)
    s = re.sub(r"(?i)<\s*li[^>]*>", "- ", s)
    s = re.sub(r"<[^>]+>", " ", s)
    s = html.unescape(s)
    s = re.sub(r"[ \t\r\f\v\xa0]+", " ", s)
    s = re.sub(r"\s*\n\s*", "\n", s)
    return s.strip()


def snippet(text: str, m: re.Match, width: int = 90) -> str:
    a, b = max(0, m.start() - width), min(len(text), m.end() + width)
    return " ".join(text[a:b].split())


def build_job(c: dict, title: str, location: str, req_id: str, url: str,
              desc: str, posted: str, design: bool = True) -> dict | None:
    """Return a job record, or None when the posting fits neither track.

    tracks: "design" = analog / mixed-signal design (the original list);
            "wide"   = RF, validation, test, product, applications in TX / Southern CA."""
    text = f"{title}\n{desc}"
    hits = [name for name, pat in ANALOG_RE if pat.search(text)]
    tracks = []
    if design and (STRONG_TITLE.search(title) or len(hits) >= 3):
        tracks.append("design")
    if wide_passes(title, [location]) and WIDE_CHIP_RE.search(text):
        tracks.append("wide")
    if not tracks:
        return None
    flags = {}
    for name, pat in FLAG_RE.items():
        m = pat.search(desc)
        if m:
            flags[name] = snippet(desc, m)
    ncg = NCG_RE.search(text)
    years = sorted({int(y) for y in YEARS_RE.findall(desc) if 0 < int(y) <= 20})
    req_id = (req_id or "").strip()
    return {
        "key": f"{c['name']}|{req_id or url}",
        "company": c["name"],
        "title": title.strip(),
        "location": location.strip(),
        "req_id": req_id,
        "url": url,
        "posted": posted or "",
        "ncg_signal": snippet(text, ncg) if ncg else "",
        "years_mentioned": years,
        "flags": flags,
        "analog_hits": hits,
        "tracks": tracks,
        "description": desc[:DESC_LIMIT],
    }


# ---------------------------------------------------------------- http

SESSION = requests.Session()
SESSION.headers.update({"User-Agent": UA, "Accept": "application/json"})
_last_hit: dict[str, float] = {}
_robots: dict[str, urllib.robotparser.RobotFileParser] = {}


class Blocked(Exception):
    """robots.txt disallows the request."""


class NeedsBrowser(Exception):
    """The site wants visitors to pass a browser check. Not retried, not worked around."""


def browser_check(r: requests.Response) -> bool:
    """Cloudflare's "Security Check" page. It can arrive as 403, 429 or 503."""
    return (r.headers.get("cf-mitigated", "").lower() == "challenge"
            or (r.status_code in (403, 429, 503) and "_cf_chl_opt" in r.text[:20000]))


def _throttle(url: str) -> None:
    host = urllib.parse.urlsplit(url).netloc
    pause = PAUSE
    if host.endswith(".myworkdayjobs.com"):
        host, pause = "myworkdayjobs.com", WORKDAY_PAUSE   # one shared clock for every tenant
    wait = pause - (time.monotonic() - _last_hit.get(host, 0.0))
    if wait > 0:
        time.sleep(wait)
    _last_hit[host] = time.monotonic()


def robots_for(base: str) -> urllib.robotparser.RobotFileParser:
    rp = _robots.get(base)
    if rp is not None:
        return rp
    rp = urllib.robotparser.RobotFileParser()
    try:
        _throttle(base)
        r = SESSION.get(base + "/robots.txt", timeout=TIMEOUT,
                        headers={"Accept": "text/plain,*/*"})
        if browser_check(r):
            raise NeedsBrowser(f"{base} answered with a browser check")
        if r.status_code in (401, 403, 429) or r.status_code >= 500:
            rp.disallow_all = True       # cannot read the rules: stay out
        elif r.status_code >= 400:
            rp.allow_all = True          # no robots.txt: no restrictions
        else:
            rp.parse(r.text.splitlines())
    except requests.RequestException:
        rp.disallow_all = True           # cannot read the rules: stay out
    _robots[base] = rp
    return rp


def allowed(url: str) -> bool:
    parts = urllib.parse.urlsplit(url)
    return robots_for(f"{parts.scheme}://{parts.netloc}").can_fetch(UA_TOKEN, url)


def request(method: str, url: str, **kw) -> requests.Response:
    if not allowed(url):
        raise Blocked(f"robots.txt disallows {url}")
    attempts = 4
    for attempt in range(attempts):
        _throttle(url)
        try:
            r = SESSION.request(method, url, timeout=TIMEOUT, **kw)
        except requests.RequestException:
            if attempt == attempts - 1:
                raise
            time.sleep(5 * (attempt + 1))
            continue
        if browser_check(r):
            raise NeedsBrowser(f"{urllib.parse.urlsplit(url).netloc} answered with a "
                               f"browser check (HTTP {r.status_code})")
        if r.status_code in (429, 500, 502, 503, 504) and attempt < attempts - 1:
            # back off longer each time: 30, 60, 120 s, or what Retry-After asks (max 300)
            wait = 30 * 2 ** attempt
            ra = r.headers.get("Retry-After", "")
            if ra.isdigit():
                wait = max(wait, int(ra))
            time.sleep(min(wait, 300))
            continue
        r.raise_for_status()
        return r
    raise RuntimeError("unreachable")


# ---------------------------------------------------------------- sources

def searches(c: dict):
    """(search word, page limit) pairs: the company's own words, then the wider track's."""
    pages = c.get("max_pages", 5)
    for term in c.get("terms") or DEFAULT_TERMS:
        yield term, pages
    for term in WIDE_TERMS:
        yield term, min(pages, 4)


def workday_us_facet(api: str) -> tuple[str, str] | None:
    data = request("POST", api, json={"appliedFacets": {}, "limit": 1, "offset": 0,
                                       "searchText": ""}).json()

    def walk(facets, parent=""):
        for f in facets or []:
            param = f.get("facetParameter") or parent
            for v in f.get("values") or []:
                if "values" in v:
                    hit = walk([v], param)
                    if hit:
                        return hit
                elif "country" in param.lower() and re.fullmatch(
                        r"\s*united states(?: of america)?\s*", v.get("descriptor", ""), re.I):
                    return param, v.get("id")
        return None

    return walk(data.get("facets"))


def workday(c: dict) -> tuple[int, list[dict]]:
    host = f"https://{c['tenant']}.{c['wd']}.myworkdayjobs.com"
    base = f"{host}/wday/cxs/{c['tenant']}/{c['site']}"
    api = f"{base}/jobs"
    us = workday_us_facet(api)

    def search(facets: dict) -> tuple[dict[str, dict], int]:
        found: dict[str, dict] = {}
        raw = 0
        for term, pages in searches(c):
            total = None
            for page in range(pages):
                body = {"appliedFacets": facets, "limit": PAGE, "offset": page * PAGE,
                        "searchText": term}
                data = request("POST", api, json=body).json()
                posts = data.get("jobPostings") or []
                if total is None:          # Workday reports the total on page 1 only
                    total = data.get("total") or 0
                raw += len(posts)
                for p in posts:
                    path = p.get("externalPath")
                    if path:
                        found.setdefault(path, p)
                if not posts or (page + 1) * PAGE >= total:
                    break
        return found, raw

    found, raw = search({us[0]: [us[1]]} if us else {})
    if us and raw == 0:          # the country filter matched nothing: retry without it
        us = None
        found, raw = search({})
    jobs = []
    for path, p in found.items():
        title = p.get("title", "")
        design = title_passes(title)
        # the list says "2 Locations" for some postings; the path still names the first one
        if not design and not wide_passes(
                title, [p.get("locationsText") or "", path.replace("-", " ")]):
            continue
        info = request("GET", base + path).json().get("jobPostingInfo") or {}
        locs = [info.get("location") or p.get("locationsText") or ""]
        locs += list(info.get("additionalLocations") or [])
        country = (info.get("country") or {}).get("descriptor", "")
        if not us and is_us(locs, country) is False:
            continue
        if us and country and is_us([], country) is False and not any(
                is_us([loc]) for loc in locs):
            continue
        req = info.get("jobReqId") or next(iter(p.get("bulletFields") or []), "")
        url = info.get("externalUrl") or f"{host}/{c['site']}{path}"
        job = build_job(c, title, "; ".join(loc for loc in locs if loc), req, url,
                        html_to_text(info.get("jobDescription", "")),
                        info.get("startDate") or p.get("postedOn", ""), design)
        if job:
            jobs.append(job)
    return raw, jobs


def greenhouse(c: dict) -> tuple[int, list[dict]]:
    url = f"https://boards-api.greenhouse.io/v1/boards/{c['board']}/jobs?content=true"
    posts = request("GET", url).json().get("jobs") or []
    jobs = []
    for p in posts:
        title = p.get("title", "")
        loc = (p.get("location") or {}).get("name", "")
        design = title_passes(title)
        if not (design or wide_passes(title, [loc])) or is_us([loc]) is False:
            continue
        desc = html_to_text(html.unescape(p.get("content", "")))
        req = str(p.get("requisition_id") or p.get("id") or "")
        job = build_job(c, title, loc, req, p.get("absolute_url", ""), desc,
                        (p.get("updated_at") or "")[:10], design)
        if job:
            jobs.append(job)
    return len(posts), jobs


def lever(c: dict) -> tuple[int, list[dict]]:
    host = "https://api.eu.lever.co" if c.get("region") == "eu" else "https://api.lever.co"
    posts = request("GET", f"{host}/v0/postings/{c['site']}?mode=json").json()
    jobs = []
    for p in posts:
        title = p.get("text", "")
        cats = p.get("categories") or {}
        locs = cats.get("allLocations") or [cats.get("location", "")]
        design = title_passes(title)
        if not (design or wide_passes(title, locs)) or is_us(locs) is False:
            continue
        parts = [p.get("descriptionPlain", "")]
        for block in p.get("lists") or []:
            parts.append(f"{block.get('text', '')}\n{html_to_text(block.get('content', ''))}")
        parts.append(p.get("additionalPlain", ""))
        created = p.get("createdAt")
        posted = (dt.datetime.fromtimestamp(created / 1000, dt.timezone.utc).date().isoformat()
                  if created else "")
        job = build_job(c, title, "; ".join(locs), p.get("id", ""), p.get("hostedUrl", ""),
                        "\n".join(x for x in parts if x), posted, design)
        if job:
            jobs.append(job)
    return len(posts), jobs


def oracle(c: dict) -> tuple[int, list[dict]]:
    """Oracle Recruiting Cloud (e.g. TI's careers site)."""
    host, site = c["host"].rstrip("/"), c.get("site", "CX")
    api = f"{host}/hcmRestApi/resources/latest"
    found: dict[str, dict] = {}
    raw = 0
    for term, pages in searches(c):
        for page in range(pages):
            finder = (f"findReqs;siteNumber={site},limit=25,offset={page * 25},"
                      f"keyword=\"{term}\",sortBy=POSTING_DATES_DESC")
            url = (f"{api}/recruitingCEJobRequisitions?onlyData=true"
                   f"&expand=requisitionList.secondaryLocations"
                   f"&finder={urllib.parse.quote(finder, safe='=;,')}")
            items = request("GET", url).json().get("items") or []
            reqs = (items[0].get("requisitionList") if items else None) or []
            total = items[0].get("TotalJobsCount", 0) if items else 0
            raw += len(reqs)
            for r in reqs:
                if r.get("Id"):
                    found.setdefault(str(r["Id"]), r)
            if not reqs or (page + 1) * 25 >= total:
                break
    jobs = []
    for rid, r in found.items():
        title = r.get("Title", "")
        locs = [r.get("PrimaryLocation", "")]
        locs += [s.get("Name", "") for s in r.get("secondaryLocations") or []]
        country = "United States" if r.get("PrimaryLocationCountry") == "US" else ""
        design = title_passes(title)
        if not (design or wide_passes(title, locs)) or (
                not country and is_us(locs) is not True):
            continue
        finder = f"ById;Id=\"{rid}\",siteNumber={site}"
        url = (f"{api}/recruitingCEJobRequisitionDetails?expand=all&onlyData=true"
               f"&finder={urllib.parse.quote(finder, safe='=;,')}")
        items = request("GET", url).json().get("items") or [{}]
        d = items[0]
        desc = "\n".join(html_to_text(d.get(k, "")) for k in (
            "ExternalDescriptionStr", "ExternalResponsibilitiesStr",
            "ExternalQualificationsStr", "CorporateDescriptionStr") if d.get(k))
        job_url = c.get("job_url", f"{host}/hcmUI/CandidateExperience/en/sites/{site}/job/{{id}}")
        job = build_job(c, title, "; ".join(x for x in locs if x), rid,
                        job_url.format(id=rid), desc, (r.get("PostedDate") or "")[:10], design)
        if job:
            jobs.append(job)
    return raw, jobs


def eightfold(c: dict) -> tuple[int, list[dict]]:
    """Eightfold career sites (e.g. careers.qualcomm.com). Tries each host in turn."""
    domain = c["domain"]
    errors = []
    for host in c["hosts"]:
        host = host.rstrip("/")
        try:
            return _eightfold(c, host, domain)
        except Blocked:
            raise
        except Exception as e:  # wrong host or blocked endpoint: try the next one
            errors.append(f"{host}: {type(e).__name__}: {e}")
    raise RuntimeError(" | ".join(errors)[:300])


def _eightfold(c: dict, host: str, domain: str) -> tuple[int, list[dict]]:
    def search(location: str | None) -> tuple[dict[str, dict], int]:
        found: dict[str, dict] = {}
        raw = 0
        for term in c.get("terms") or DEFAULT_TERMS:
            for page in range(c.get("max_pages", 5)):
                params = {"domain": domain, "query": term, "start": page * 10, "num": 10,
                          "sort_by": "relevance"}
                if location:
                    params["location"] = location
                data = request("GET", f"{host}/api/apply/v2/jobs?"
                               + urllib.parse.urlencode(params)).json()
                positions = data.get("positions") or []
                raw += len(positions)
                for p in positions:
                    if p.get("id") is not None:
                        found.setdefault(str(p["id"]), p)
                if not positions or (page + 1) * 10 >= (data.get("count") or 0):
                    break
        return found, raw

    found, raw = search(c.get("location", "United States"))
    if raw == 0:                 # the location filter matched nothing: retry without it
        found, raw = search(None)
    jobs = []
    for pid, p in found.items():
        title = p.get("name", "")
        locs = p.get("locations") or [p.get("location", "")]
        if not title_passes(title) or is_us(locs) is False:
            continue
        d = request("GET", f"{host}/api/apply/v2/jobs/{pid}?"
                    + urllib.parse.urlencode({"domain": domain})).json()
        req = str(p.get("ats_job_id") or d.get("ats_job_id") or pid)
        url = (p.get("canonicalPositionUrl") or d.get("canonicalPositionUrl")
               or f"{host}/careers/job/{pid}")
        created = p.get("t_create") or d.get("t_create")
        posted = (dt.datetime.fromtimestamp(created, dt.timezone.utc).date().isoformat()
                  if isinstance(created, (int, float)) else "")
        job = build_job(c, title, "; ".join(x for x in locs if x), req, url,
                        html_to_text(d.get("job_description", "")), posted)
        if job:
            jobs.append(job)
    return raw, jobs


APPLE = "https://jobs.apple.com"
# Apple's analog / mixed-signal verification and modeling roles are worth a look
# (the triage files them as B), so for Apple these words do not exclude a title
# that also names analog, mixed-signal, AMS, PMU or PMIC work.
AMS_TITLE = re.compile(r"mixed[\s-]*signal|analog|\bams\b|\bpmu\b|pmic", re.I)
DV_WORDS = re.compile(r"verification|\bdv\b|model(?:l)?ing|digital", re.I)


def _apple_data(url: str) -> dict:
    """Apple builds each careers page from JSON embedded in the HTML as
    window.__staticRouterHydrationData = JSON.parse("<JSON in a string literal>")."""
    page = request("GET", url, headers={"Accept": "text/html,application/xhtml+xml"}).text
    i = page.find("__staticRouterHydrationData")
    j = page.find('JSON.parse("', i) if i >= 0 else -1
    if j < 0:
        raise RuntimeError(f"embedded job data not found (page layout changed?): {url}")
    literal, _ = json.JSONDecoder().raw_decode(page, j + len("JSON.parse("))
    return json.loads(literal).get("loaderData") or {}


def _plain(s: str) -> str:
    s = html.unescape(s or "")
    s = re.sub(r"[ \t\r\f\v\xa0]+", " ", s)
    return re.sub(r"\s*\n\s*", "\n", s).strip()


def apple(c: dict) -> tuple[int, list[dict]]:
    """jobs.apple.com: keyword search pages (US only), then each posting's page."""
    found: dict[str, dict] = {}
    raw = 0
    for term, pages in searches(c):
        for page in range(1, pages + 1):
            query = urllib.parse.urlencode({"key": term, "location": "united-states-USA",
                                            "sort": "newest", "page": page})
            s = _apple_data(f"{APPLE}/en-us/search?{query}").get("search") or {}
            posts = s.get("searchResults") or []
            raw += len(posts)
            for p in posts:
                # one posting can be listed once per location ("200691120-0836",
                # "200691120-3543"); positionId is the shared role number
                pid = str(p.get("positionId") or str(p.get("id", "")).split("-")[0])
                if pid:
                    found.setdefault(pid, p)
            if not posts or page * PAGE >= (s.get("totalRecords") or 0):
                break
    teams = set(c.get("teams") or [])
    jobs = []
    for pid, p in found.items():
        title = p.get("postingTitle", "")
        if teams and (p.get("team") or {}).get("teamCode") not in teams:
            continue
        check = title
        if c.get("allow_ams_dv") and AMS_TITLE.search(title):
            check = DV_WORDS.sub(" ", title)
        design = title_passes(check)
        names = [f"{x.get('name') or x.get('city') or ''}, {x.get('stateProvince') or ''}"
                 for x in p.get("locations") or []]
        if not (design or wide_passes(title, names)):
            continue
        number = p.get("reqId") or p.get("id") or pid
        url = f"{APPLE}/en-us/details/{number}/{p.get('transformedPostingTitle') or ''}".rstrip("/")
        d = (_apple_data(url).get("jobDetails") or {}).get("jobsData") or {}
        locs = []
        for loc in d.get("locations") or p.get("locations") or []:
            name, state = loc.get("name") or loc.get("city") or "", loc.get("stateProvince") or ""
            locs.append(f"{name}, {state}" if state and state not in name else name)
        parts = [d.get("jobSummary") or p.get("jobSummary"), d.get("description")]
        if d.get("minimumQualifications"):
            parts.append("Minimum Qualifications\n" + d["minimumQualifications"])
        if d.get("preferredQualifications"):
            parts.append("Preferred Qualifications\n" + d["preferredQualifications"])
        desc = _plain("\n\n".join(x for x in parts if x))
        posted = (d.get("postDateInGMT") or p.get("postDateInGMT") or "")[:10]
        job = build_job(c, title, "; ".join(x for x in locs if x), pid, url, desc, posted,
                        design)
        if job:
            jobs.append(job)
    return raw, jobs


FETCHERS = {"workday": workday, "greenhouse": greenhouse, "lever": lever, "oracle": oracle,
            "eightfold": eightfold, "apple": apple}


# ---------------------------------------------------------------- run

def write_json(path: Path, obj) -> None:
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")


def write_wide(jobs: list[dict], ok: set[str], today: str) -> None:
    """data/wide_jobs.json: every open posting of the wider track, with first_seen.

    A company that was not checked today keeps its postings from the last good check
    (see last_checked), so one bad day does not look like everything closed."""
    path = DATA / "wide_jobs.json"
    old = {j["key"]: j for j in json.loads(path.read_text("utf-8"))["jobs"]} if path.exists() else {}
    now = {}
    for j in jobs:
        now[j["key"]] = {**j, "first_seen": old.get(j["key"], {}).get("first_seen", today),
                         "last_checked": today}
    closed = [{f: j.get(f) for f in ("key", "company", "title", "url", "first_seen")}
              for k, j in old.items() if j["company"] in ok and k not in now]
    for k, j in old.items():
        if j["company"] not in ok:
            now.setdefault(k, j)
    write_json(path, {"run_date": today, "closed_today": closed,
                      "jobs": sorted(now.values(), key=lambda j: (j["company"], j["title"]))})


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", help="run one company by name and print results")
    args = ap.parse_args()

    companies = yaml.safe_load((ROOT / "companies.yaml").read_text(encoding="utf-8"))
    if args.only:
        companies = [c for c in companies if c["name"].lower() == args.only.lower()]
        if not companies:
            print(f"no company named {args.only!r}", file=sys.stderr)
            return 2

    today = dt.datetime.now(ZoneInfo("America/Los_Angeles")).date().isoformat()
    found: dict[str, dict] = {}       # both tracks
    health: dict[str, dict] = {}

    workday_closed = ""   # why Workday is left alone for the rest of this run

    def run_one(c: dict, retry: bool = False) -> None:
        nonlocal workday_closed
        if c["ats"] == "workday":
            if workday_closed:
                health[c["name"]] = {"status": "needs_browser", "ats": c["ats"], "seconds": 0.0,
                                     "detail": f"not asked: {workday_closed}"}
                print(c["name"], json.dumps(health[c["name"]], ensure_ascii=False), flush=True)
                return
            time.sleep(WORKDAY_GAP)
        t0 = time.monotonic()
        try:
            raw, jobs = FETCHERS[c["ats"]](c)
            health[c["name"]] = {"status": "ok", "ats": c["ats"], "raw_results": raw,
                                 "matched": sum("design" in j["tracks"] for j in jobs),
                                 "matched_wide": sum("wide" in j["tracks"] for j in jobs)}
            for j in jobs:
                found.setdefault(j["key"], j)
        except NeedsBrowser as e:
            health[c["name"]] = {"status": "needs_browser", "ats": c["ats"],
                                 "detail": str(e)[:300]}
            if c["ats"] == "workday":   # one platform, one check: leave all of it alone today
                workday_closed = "Workday answered with a browser check earlier in this run"
        except Blocked as e:
            health[c["name"]] = {"status": "blocked_by_robots", "ats": c["ats"],
                                 "detail": str(e)[:300]}
        except Exception as e:  # keep going: one broken site must not stop the run
            health[c["name"]] = {"status": "error", "ats": c["ats"],
                                 "detail": f"{type(e).__name__}: {e}"[:300]}
        health[c["name"]]["seconds"] = round(time.monotonic() - t0, 1)
        if retry:
            health[c["name"]]["retried"] = True
        print(c["name"], json.dumps(health[c["name"]], ensure_ascii=False), flush=True)

    # Apple (slowest) last
    order = {"workday": 0, "apple": 2}
    companies = sorted(companies, key=lambda c: order.get(c["ats"], 1))
    for c in companies:
        run_one(c)

    # one more round, after a rest, for companies that failed
    # (not for robots.txt blocks or browser checks)
    failed = [c for c in companies if health[c["name"]]["status"] == "error"]
    if failed and not args.only:
        print(f"retrying {len(failed)} companies in {RETRY_ROUND_WAIT}s", flush=True)
        time.sleep(RETRY_ROUND_WAIT)
        for c in failed:
            run_one(c, retry=True)

    if args.only:
        for j in found.values():
            print(f"- [{'+'.join(j['tracks'])}] {j['title']} | {j['location']} | {j['req_id']} | {j['url']}")
        return 0

    DATA.mkdir(exist_ok=True)
    seen_path = DATA / "seen.json"
    baseline = not seen_path.exists()
    seen: dict[str, dict] = {} if baseline else json.loads(seen_path.read_text("utf-8"))
    ok = {name for name, h in health.items() if h["status"] == "ok"}
    open_jobs = {k: j for k, j in found.items() if "design" in j["tracks"]}
    write_wide([j for j in found.values() if "wide" in j["tracks"]], ok, today)

    # A company seen for the first time (newly added, or failing until now) is a
    # baseline for that company: record its postings, but do not report them as new.
    known = {s["company"] for s in seen.values()}
    fresh = [j for k, j in open_jobs.items() if not seen.get(k, {}).get("open")]
    new = [j for j in fresh if baseline or j["company"] in known]
    baseline_jobs = [] if baseline else [j for j in fresh if j["company"] not in known]
    closed = []
    for k, s in seen.items():
        if s.get("open") and s["company"] in ok and k not in open_jobs:
            s["open"] = False
            s["closed_on"] = today
            closed.append({"key": k, **{f: s.get(f) for f in
                                        ("company", "title", "url", "first_seen", "last_seen")}})
    for k, j in open_jobs.items():
        s = seen.setdefault(k, {"company": j["company"], "title": j["title"],
                                "url": j["url"], "first_seen": today})
        s.update(last_seen=today, open=True)
        s.pop("closed_on", None)
        j["first_seen"] = s["first_seen"]

    jobs_sorted = sorted(open_jobs.values(), key=lambda j: (j["company"], j["title"]))
    new_sorted = sorted(new, key=lambda j: (j["company"], j["title"]))
    write_json(DATA / "open_jobs.json", {"run_date": today, "jobs": jobs_sorted})
    write_json(DATA / "new_jobs.json", {
        "run_date": today, "baseline": baseline, "jobs": new_sorted,
        # first-time postings from companies added after the first run; triaged by hand
        "baseline_jobs": sorted(baseline_jobs, key=lambda j: (j["company"], j["title"])),
    })
    write_json(DATA / "closed_jobs.json", {"run_date": today, "jobs": closed})
    write_json(DATA / "health.json", {"run_date": today, "companies": health})
    write_json(seen_path, seen)

    lines = [f"# Job radar — {today}", ""]
    if baseline:
        lines += ["First run: every open match is listed as new (baseline).", ""]
    if baseline_jobs:
        lines += [f"Newly added companies: {len(baseline_jobs)} postings recorded as baseline.", ""]
    lines += [f"- Open matches: {len(jobs_sorted)}", f"- New today: {len(new_sorted)}",
              f"- Closed since last run: {len(closed)}", "",
              "| Company | Status | Matched | Seconds |", "|---|---|---|---|"]
    for name, h in health.items():
        lines.append(f"| {name} | {h['status']} | {h.get('matched', '')} | {h['seconds']} |")
    if new_sorted:
        lines += ["", "## New today", ""]
        lines += [f"- {j['company']} — [{j['title']}]({j['url']}) — {j['location']}"
                  for j in new_sorted]
    (DATA / "summary.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"open={len(jobs_sorted)} new={len(new_sorted)} closed={len(closed)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
