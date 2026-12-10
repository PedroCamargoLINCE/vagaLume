"""Brazilian roles at multinationals that hire through Workday.

Many big employers in Brazil (Santander, P&G, Citi, Mondelēz, Accenture,
Hitachi...) run their career sites on Workday. Each site has the same public
JSON search endpoint (the one radar/sources/nvidia.py uses):

  POST https://{tenant}.wd{N}.myworkdayjobs.com/wday/cxs/{tenant}/{site}/jobs

For each site in config/companies.yaml (section `workday_brazil`) we:
  1. ask for one job just to read the site's filters ("facets");
  2. pick the country filter that has Brazil (Workday uses the same id for
     Brazil on every site) and, when the site has one, the "job type"
     filter values for interns / apprentices / trainees. Some sites (GE
     Vernova, Toyota, J&J) have no country filter, only cities: then we pick
     the cities that are Brazilian (radar/places.py);
  3. page through those jobs, 20 at a time.
Sites without a job-type filter are searched for Brazil only, and we keep the
titles that look like student roles.

Section `workday_global` lists employers with many internships abroad
(Airbus, Thales, ZEISS, NXP...): there we skip the country filter and use
only the job-type filter (named workerSubType, Worker_Type, Contract_Type...
depending on the site), or, when a site has none, title searches.
"""

from __future__ import annotations

import logging
import re
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from typing import Any, Iterator

from ..http import get_json, post_json
from ..labels import classify_regions, is_student_candidate
from ..models import Opportunity
from ..places import ALSO_ABROAD, city_state
from ..workplace import REMOTE_PLACE
from . import SourceResult
from .nvidia import _posted

log = logging.getLogger(__name__)

NAME = "workday"
BRAZIL_ID = "1a29bb1357b240ab99a2fa755cc87c0e"  # Workday's id for Brazil, the same on every site
PAGE_SIZE = 20  # Workday refuses bigger pages
RATE_LIMIT_PAUSE_SECONDS = 180  # before trying again the sites that answered 429 (a minute was not enough for Accenture)
# Since 2026-11-18 most Workday servers answer 429 to GitHub's machines. Each refused request waits up to a
# minute before giving up (radar/http.py), so the source must stop by itself instead of running for hours:
BUDGET_SECONDS = 30 * 60  # the whole source; sites not finished by then are tried again the next day
RETRY_AT_MOST = 5  # the second try for 429s is for one or two moody sites, not for a block
PER_HOST = 4  # sites asked at once on the same Workday server (wd1, wd3, wd5...), which share a rate limit
HOST_REFUSALS = 3  # a server that refused this many sites and answered none is refusing all: skip its other sites
MAX_PAGES = 15
MAX_PAGES_GLOBAL = 40  # Airbus has ~600 student jobs
STUDENT_TYPE = re.compile(r"intern|estagi|apprenti|aprendiz|trainee|student|co-?op|praktik|stagi|\bstage\b|alternan"
                          r"|thesis|placement|becari|practicante|pasant", re.I)
# The job-type filter's name differs between sites.
TYPE_FACET = re.compile(r"subtype|worker_?type|employee_?type|contract_?type|job_?type|time_?type_?student", re.I)
# Title searches for global sites without a job-type filter.
GLOBAL_SEARCHES = ["intern", "student", "stage", "praktikum", "thesis", "trainee", "summer"]


def base_url(site: dict[str, Any]) -> str:
    return f"https://{site['tenant']}.wd{site['wd']}.myworkdayjobs.com"


def api_url(site: dict[str, Any]) -> str:
    return f"{base_url(site)}/wday/cxs/{site['tenant']}/{site['site']}/jobs"


def _facet_values(facets: list[dict[str, Any]], parameter: str = "") -> Iterator[tuple[str, dict[str, Any]]]:
    """Every (facet parameter, value) pair, including values nested in groups."""
    for facet in facets or []:
        name = str(facet.get("facetParameter") or parameter)
        for value in facet.get("values") or []:
            if value.get("values"):  # a group such as "locationMainGroup"
                yield from _facet_values([value], name)
            else:
                yield name, value


def choose_facets(data: dict[str, Any]) -> tuple[dict[str, list[str]], bool]:
    """(filters to apply, whether they include a student job-type filter)."""
    applied: dict[str, list[str]] = {}
    student_ids: dict[str, list[str]] = {}
    for parameter, value in _facet_values(data.get("facets") or []):
        if value.get("id") == BRAZIL_ID and parameter not in applied:
            applied[parameter] = [BRAZIL_ID]
        if TYPE_FACET.search(parameter) and STUDENT_TYPE.search(str(value.get("descriptor") or "")):
            student_ids.setdefault(parameter, []).append(str(value["id"]))
    if not applied:
        cities = brazilian_cities(data)
        if not cities:
            raise ValueError("this site has no Brazil filter")
        applied["locations"] = cities
    applied.update(student_ids)
    return applied, bool(student_ids)


def _is_brazilian(place: str) -> bool:
    """ "São José dos Campos, São Paulo, Brazil", "Sao Paulo", "Taubate" yes; "Buenos Aires", "Abidjan" no."""
    if re.search(r"bra[sz]il", place, re.I):
        return True
    if "," in place:
        return False  # "Irvine, California, United States": full names say their country ("PA", "SC" are US states too)
    return bool(city_state(place)) and place.strip().lower() not in ALSO_ABROAD


def brazilian_cities(data: dict[str, Any]) -> list[str]:
    """Ids of the Brazilian cities in a site's "locations" filter (for sites without a country filter)."""
    return [str(value["id"]) for parameter, value in _facet_values(data.get("facets") or [])
            if parameter == "locations" and _is_brazilian(str(value.get("descriptor") or ""))]


def student_facets(data: dict[str, Any]) -> dict[str, list[str]]:
    """The job-type filter values for students (global sites)."""
    found: dict[str, list[str]] = {}
    for parameter, value in _facet_values(data.get("facets") or []):
        if TYPE_FACET.search(parameter) and STUDENT_TYPE.search(str(value.get("descriptor") or "")):
            found.setdefault(parameter, []).append(str(value["id"]))
    return found


# Vocational training for school leavers, not university students (like jovem aprendiz): left out
# even when the site files it under its apprentice job type.
VOCATIONAL = re.compile(r"\bausbildung|\bazubi\b|jovem aprendiz", re.I)


def parse(data: dict[str, Any], site: dict[str, Any], from_student_facet: bool, today: date | None = None,
          brazil: bool = True) -> list[Opportunity]:
    today = today or date.today()
    items: list[Opportunity] = []
    for job in data.get("jobPostings") or []:
        title = str(job.get("title", "")).strip()
        if not job.get("externalPath"):
            continue  # a stub with only its ID (Thales, Valeo): nothing to link to
        if not (from_student_facet or is_student_candidate(title)) or VOCATIONAL.search(title):
            continue
        place = str(job.get("locationsText") or "")
        if brazil:
            # The Brazil filter guarantees a Brazilian location; "2 Locations" doesn't say which.
            location = place if re.search(r"bra[sz]il", place, re.I) else f"{place}, Brazil" if place else "Brazil"
        else:
            location = place
        items.append(
            Opportunity(
                title=title,
                org=str(site.get("name") or site["tenant"]),
                source=NAME,
                url=f"{base_url(site)}/en-US/{site['site']}{job['externalPath']}",
                location=location,
                remote=bool(REMOTE_PLACE.search(place)),
                posted_date=_posted(str(job.get("postedOn") or ""), today),
                hints=["student"] if from_student_facet else [],
            )
        )
    return items


# Brazilian companies file their "Summer Job" (estágio de férias, December to February) under the
# team's job family, not under the internship job type (Equifax: "Data and Analytics"). So in Brazil we
# also search these words with no job-type filter; only student-looking titles are kept.
BRAZIL_SEARCHES = ["summer", "férias"]  # few requests: some sites (Accenture) answer 429 to more


def _brazil_searches(url: str, applied: dict[str, list[str]], site: dict[str, Any], seen: set[str],
                     country: str = "") -> tuple[list[Opportunity], int]:
    items: list[Opportunity] = []
    made = 0
    for search in BRAZIL_SEARCHES:
        found, pages = _pages(url, applied, search, site, False, country) if country else _brazil_pages(url, applied, search, site)
        made += pages
        items += [o for o in found if o.url not in seen and not seen.add(o.url)]
    return items, made


def _brazil_pages(url: str, applied: dict[str, list[str]], search: str, site: dict[str, Any]) -> tuple[list[Opportunity], int]:
    data = post_json(url, {"appliedFacets": applied, "limit": PAGE_SIZE, "offset": 0, "searchText": search})
    return parse(data, site, False), 1


def fetch_site(site: dict[str, Any]) -> tuple[list[Opportunity], int]:
    """All Brazilian student roles of one Workday site, and how many requests it took."""
    url = api_url(site)
    first = post_json(url, {"appliedFacets": {}, "limit": 1, "offset": 0, "searchText": ""})
    applied, student_facet = choose_facets(first)
    items: list[Opportunity] = []
    requests_made = 1
    total = 0
    for page in range(MAX_PAGES):
        _check_time()
        data = post_json(url, {"appliedFacets": applied, "limit": PAGE_SIZE, "offset": page * PAGE_SIZE, "searchText": ""})
        requests_made += 1
        items.extend(parse(data, site, student_facet))
        total = total or int(data.get("total") or 0)  # Workday sends the total on the first page only
        if (page + 1) * PAGE_SIZE >= total or not data.get("jobPostings"):
            break
    if student_facet:  # summer jobs filed outside the internship job type
        brazil_only = {k: v for k, v in applied.items() if not TYPE_FACET.search(k)}
        more, made = _brazil_searches(url, brazil_only, site, {o.url for o in items})
        items += more
        requests_made += made
    return items, requests_made


def _pages(url: str, applied: dict[str, list[str]], search: str, site: dict[str, Any], student_facet: bool,
           country: str = "") -> tuple[list[Opportunity], int]:
    items: list[Opportunity] = []
    total = 0
    for page in range(MAX_PAGES_GLOBAL):
        _check_time()
        data = post_json(url, {"appliedFacets": applied, "limit": PAGE_SIZE, "offset": page * PAGE_SIZE, "searchText": search})
        for opp in parse(data, site, student_facet, brazil=False):
            # "Toulouse Area" alone doesn't say the country; the country filter we used does.
            if country and country.lower() not in opp.location.lower():
                opp.location = f"{opp.location}, {country}" if opp.location else country
            items.append(opp)
        total = total or int(data.get("total") or 0)  # Workday sends the total on the first page only
        if (page + 1) * PAGE_SIZE >= total or not data.get("jobPostings"):
            return items, page + 1
    return items, MAX_PAGES_GLOBAL


def _countries(data: dict[str, Any]) -> tuple[str, list[tuple[str, str]]]:
    """The site's country filter: (its name, [(id, country)]) for countries with jobs."""
    for parameter, value in _facet_values(data.get("facets") or []):
        if "country" in parameter.lower():
            values = [(str(v["id"]), str(v.get("descriptor") or "")) for p, v in _facet_values(data.get("facets") or [])
                      if p == parameter and v.get("count", 1)]
            return parameter, values
    return "", []


MAX_DETAILS = 150  # job pages read per site to learn where a role is


def _fill_places(items: list[Opportunity], site: dict[str, Any]) -> int:
    """ "2 Locations" or a bare "Belfort" doesn't say the country: read the job's own page,
    which does ("Massy", country France). Returns how many pages were read."""
    unknown = [o for o in items if classify_regions(o.location, o.remote) == ["unknown"]][:MAX_DETAILS]
    for opp in unknown:
        if time.monotonic() > _deadline:
            break  # keep the roles found; their place stays as the list gave it
        path = opp.url.split(f"/{site['site']}", 1)[-1]
        try:
            info = get_json(f"{base_url(site)}/wday/cxs/{site['tenant']}/{site['site']}{path}").get("jobPostingInfo") or {}
        except Exception:  # noqa: BLE001 - keep the role with what we have
            continue
        country = str((info.get("country") or {}).get("descriptor") or "")
        places = [str(p) for p in [info.get("location"), *(info.get("additionalLocations") or [])] if p]
        if places or country:
            first = ", ".join(p for p in (places[0] if places else "", country) if p)
            opp.location = " / ".join([first, *places[1:]])
    return len(unknown)


def fetch_site_global(site: dict[str, Any]) -> tuple[list[Opportunity], int]:
    """Student roles of one Workday site in every country, and how many requests it took."""
    items, made = _fetch_site_global(site)
    return items, made + _fill_places(items, site)


def _fetch_site_global(site: dict[str, Any]) -> tuple[list[Opportunity], int]:
    url = api_url(site)
    first = post_json(url, {"appliedFacets": {}, "limit": 1, "offset": 0, "searchText": ""})
    facets = student_facets(first)
    if facets:
        # Ask for the student roles once, to learn in which countries they are, then country by country.
        probe = post_json(url, {"appliedFacets": facets, "limit": 1, "offset": 0, "searchText": ""})
        parameter, countries = _countries(probe)
        if not parameter:
            items, made = _pages(url, facets, "", site, True)
            return items, made + 2
        items, made = [], 2
        for country_id, country in countries:
            _check_time()
            found, pages = _pages(url, {**facets, parameter: [country_id]}, "", site, True, country)
            items += found
            made += pages
        # Brazil's summer jobs may sit outside the student job type (see BRAZIL_SEARCHES).
        _, every_country = _countries(first)
        brazil = [cid for cid, name in every_country if re.search(r"bra[sz]il", name, re.I)]
        if brazil:
            more, pages = _brazil_searches(url, {parameter: brazil}, site, {o.url for o in items}, "Brazil")
            items += more
            made += pages
        return items, made
    items, made, seen = [], 1, set()
    for search in GLOBAL_SEARCHES:
        found, pages = _pages(url, {}, search, site, False)
        made += pages
        items += [o for o in found if o.url not in seen and not seen.add(o.url)]
    return items, made


class OutOfTime(Exception):
    """The source's time is up: this site is left for the next day."""


_deadline = float("inf")  # time.monotonic() when the source's BUDGET_SECONDS run out (set by fetch)


def _check_time() -> None:
    if time.monotonic() > _deadline:
        raise OutOfTime(f"not finished within {BUDGET_SECONDS // 60} minutes; tried again tomorrow")


def fetch(config: dict[str, Any]) -> SourceResult:
    """Every site, 8 at a time (each site is a different company's server, asked one request at a time),
    at most PER_HOST at a time on one Workday server, and BUDGET_SECONDS for all of them."""
    global _deadline
    _deadline = time.monotonic() + BUDGET_SECONDS
    result = SourceResult()
    sites = [(s, fetch_site) for s in config.get("companies", {}).get("workday_brazil") or []]
    sites += [(s, fetch_site_global) for s in config.get("companies", {}).get("workday_global") or []]
    hosts: dict[int, threading.Semaphore] = {}
    refusals: Counter[int] = Counter()
    answered: Counter[int] = Counter()  # sites a server did answer today: it isn't refusing everyone
    lock = threading.Lock()

    def run(job: tuple[dict[str, Any], Any]) -> tuple[dict[str, Any], Any]:
        site, fetch_one = job
        host = int(site.get("wd", 1))
        with lock:
            gate = hosts.setdefault(host, threading.Semaphore(PER_HOST))
        with gate:
            try:
                _check_time()
                if refusals[host] >= HOST_REFUSALS and not answered[host]:
                    raise OutOfTime(f"skipped: wd{host} refused {refusals[host]} sites with 429 today")
                outcome = fetch_one(site)
                with lock:
                    answered[host] += 1
                return site, outcome
            except Exception as error:  # noqa: BLE001
                if "429" in str(error) and not isinstance(error, OutOfTime):
                    with lock:
                        refusals[host] += 1
                return site, error

    with ThreadPoolExecutor(max_workers=8) as pool:
        outcomes = list(pool.map(run, sites))  # map keeps the config order
    # Some sites (Accenture, Salesforce) answer "429 Too Many Requests" on and off, even to a first
    # request: once the others are done, try those again, one at a time. Not when many did: that's a block,
    # and trying each again would take hours (as from 2026-11-18 to 12-10, when no run finished).
    slow = [i for i, (_, outcome) in enumerate(outcomes) if isinstance(outcome, Exception) and "429" in str(outcome)
            and not isinstance(outcome, OutOfTime)]
    blocked = any(count >= HOST_REFUSALS and not answered[host] for host, count in refusals.items())
    if slow and not blocked and len(slow) <= RETRY_AT_MOST and time.monotonic() + RATE_LIMIT_PAUSE_SECONDS < _deadline:
        time.sleep(RATE_LIMIT_PAUSE_SECONDS)
        refusals.clear()
        for i in slow:
            outcomes[i] = run(sites[i])
    for site, outcome in outcomes:
        if isinstance(outcome, Exception):
            result.checked += 1
            log.warning("Workday %s failed: %s", site.get("tenant"), outcome)
            result.errors.append(f"{site.get('name') or site.get('tenant')}: {outcome}")
            result.failed_orgs.add(str(site.get("name") or site["tenant"]))
        else:
            items, requests_made = outcome
            result.items.extend(items)
            result.checked += requests_made
    return result
