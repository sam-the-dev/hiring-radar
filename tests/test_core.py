"""Offline tests: no API keys or network needed.   Run:  python -m unittest -v

Every outside call (LinkedIn, Google/Serper, Gemini, Hunter, DNS) is replaced with a fake that
returns known data, so we test OUR logic: parsing, dedupe, scoring, persona waterfall, email waterfall.
"""

import csv
import glob
import importlib.util
import os
import sys
import tempfile
import unittest
from datetime import date, timedelta
from types import SimpleNamespace
from unittest import mock

from radar import contacts, emails, scoring
from radar.models import Company, Job, company_key
from radar.sources import ats, linkedin, linkedin_apify
from radar.store import CsvStore

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def read_rows(path):
    with open(path, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def load_script(name):
    """radar.py and enrich.py are scripts, not modules, so load them by path."""
    spec = importlib.util.spec_from_file_location(f"{name}_cli", os.path.join(ROOT, f"{name}.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


CARDS_HTML = """
<li><div class="base-card job-search-card" data-entity-urn="urn:li:jobPosting:4100000001">
  <a class="base-card__full-link" href="https://in.linkedin.com/jobs/view/sdr-at-leadkart-4100000001?trk=x"></a>
  <h3 class="base-search-card__title"> Sales Development Representative </h3>
  <h4 class="base-search-card__subtitle"><a href="https://in.linkedin.com/company/leadkart?trk=y">LeadKart</a></h4>
  <span class="job-search-card__location">Bengaluru, Karnataka, India</span>
  <time class="job-search-card__listdate" datetime="2026-12-08">2 days ago</time>
</div></li>
<li><div class="base-card job-search-card" data-entity-urn="urn:li:jobPosting:4100000002">
  <h3 class="base-search-card__title">BDR</h3>
  <h4 class="base-search-card__subtitle"><a href="https://in.linkedin.com/company/finstack">FinStack Pvt Ltd</a></h4>
  <span class="job-search-card__location">Pune, India</span>
</div></li>
"""

CONFIG = {
    "persona_brackets": [
        {"max_size": 50, "order": ["founder", "ceo", "head_sales"]},
        {"max_size": 99999, "order": ["head_sales", "talent"]},
    ],
    "default_bracket_when_size_unknown": 0,
    "persona_keywords": {
        "founder": ["founder", "co-founder"], "ceo": ["ceo"], "head_sales": ["head of sales"],
        "talent": ["talent acquisition"],
    },
}


def fake_google(query, key, num=20, country="in"):
    if "linkedin.com/in" in query:
        return [
            {"link": "https://in.linkedin.com/in/asha", "title": "Asha Rao - Head of Sales - LeadKart | LinkedIn", "snippet": ""},
            {"link": "https://in.linkedin.com/in/rohan", "title": "Rohan Mehta - Co-founder & CEO - LeadKart | LinkedIn", "snippet": ""},
            {"link": "https://in.linkedin.com/in/x", "title": "Random Person - Engineer - OtherCo | LinkedIn", "snippet": ""},
        ]
    if "official website" in query:
        return [{"link": "https://www.leadkart.com/about"}]
    if query.startswith('"@'):
        return [{"title": "Contact", "snippet": "write to priya.sharma@leadkart.com or sales@leadkart.com"}]
    return []


class TestParsing(unittest.TestCase):
    def test_company_key_merges_variants(self):
        self.assertEqual(company_key("FinStack Pvt Ltd"), company_key("Finstack"))
        self.assertEqual(company_key("Lead-Kart Private Limited"), "leadkart")

    def test_linkedin_cards(self):
        cards = linkedin.parse_cards(CARDS_HTML)
        self.assertEqual(len(cards), 2)
        self.assertEqual(cards[0]["company"], "LeadKart")
        self.assertEqual(cards[0]["job_id"], "4100000001")
        self.assertEqual(cards[0]["posted"], "2026-12-08")
        self.assertEqual(cards[0]["company_url"], "https://in.linkedin.com/company/leadkart")

    def test_apify_rows_both_actors(self):
        lh = {"jobId": "9", "title": "SDR", "company": "LeadKart", "companyUrl": "https://in.linkedin.com/company/leadkart?x=1",
              "location": "Pune", "postedAt": "2026-12-08T10:00:00Z", "url": "https://in.linkedin.com/jobs/view/9?trk=a"}
        fc = {"jobId": 9, "title": "SDR", "companyName": "LeadKart", "jobUrl": "https://in.linkedin.com/jobs/view/9",
              "description": "We sell to SMBs"}
        info, job = linkedin_apify.to_job(lh)
        self.assertEqual((info["name"], job.job_id, job.posted, job.url),
                         ("LeadKart", "9", "2026-12-08", "https://in.linkedin.com/jobs/view/9"))
        self.assertEqual(info["linkedin_url"], "https://in.linkedin.com/company/leadkart")
        info, job = linkedin_apify.to_job(fc)
        self.assertEqual((info["name"], info["description"], job.job_id), ("LeadKart", "We sell to SMBs", "9"))
        self.assertIsNone(linkedin_apify.to_job({"title": "SDR"}))

    def test_curious_coder_row(self):
        row = {"id": "4100", "link": "https://www.linkedin.com/jobs/view/4100?refId=x", "title": "SDR",
               "companyName": "LeadKart", "companyLinkedinUrl": "https://www.linkedin.com/company/leadkart/",
               "location": "Pune", "postedAt": "2026-12-09", "descriptionText": "B2B SaaS",
               "companyWebsite": "https://leadkart.com", "companyEmployeesCount": 42,
               "jobPosterName": "Asha Rao", "jobPosterTitle": "Head of Sales", "jobPosterProfileUrl": "https://in.linkedin.com/in/asha"}
        info, job = linkedin_apify.to_job(row)
        self.assertEqual((job.job_id, job.url, job.posted), ("4100", "https://www.linkedin.com/jobs/view/4100", "2026-12-09"))
        self.assertEqual((info["size"], info["website"], info["poster_name"]), (42, "https://leadkart.com", "Asha Rao"))

    def test_apify_drops_jobs_older_than_window(self):
        old = {"id": "1", "title": "SDR", "companyName": "OldCo", "postedAt": "2020-01-01"}
        new = {"id": "2", "title": "SDR", "companyName": "NewCo", "postedAt": date.today().isoformat()}
        fake = {"POST": {"data": {"id": "r", "status": "SUCCEEDED", "defaultDatasetId": "d"}}}
        calls = []

        def fake_request(m, path, tok, **kw):
            calls.append(path)
            return fake["POST"] if m == "POST" else [old, new]

        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(linkedin_apify, "CACHE_DIR", tmp), \
                mock.patch("radar.sources.linkedin_apify._request", fake_request):
            got = linkedin_apify.collect(["SDR"], "India", 30, "tok")
            self.assertEqual([i["name"] for i, _ in got], ["NewCo"])
            n = len(calls)
            again = linkedin_apify.collect(["SDR"], "India", 30, "tok")      # same search, same day
            self.assertEqual(len(calls), n)                                   # served from the saved copy: $0
            self.assertEqual([i["name"] for i, _ in again], ["NewCo"])

    def test_curious_coder_input(self):
        a = linkedin_apify.build_input("curious_coder/linkedin-jobs-scraper", ["SDR", "Inside Sales"], "India", 30, None)
        self.assertEqual(len(a["urls"]), 2)
        self.assertIn("keywords=Inside+Sales", a["urls"][1])
        self.assertIn("f_TPR=r2592000", a["urls"][0])
        self.assertNotIn("limitPerSource", a)
        self.assertEqual(linkedin_apify.build_input("curious_coder/x", ["SDR"], "India", 1, 25)["limitPerSource"], 25)

    def test_apify_input_per_actor(self):
        a = linkedin_apify.build_input("leadharbor/linkedin-jobs-scraper", ["SDR"], "India", 30, 25, False)
        self.assertEqual((a["datePosted"], a["maxJobsPerKeyword"]), ("month", 25))
        b = linkedin_apify.build_input("fetch_cat/linkedin-jobs-scraper", ["SDR", "BDR"], "India", 1, 25, False)
        self.assertEqual((b["datePosted"], b["maxItems"]), ("past24h", 50))

    def test_ats_helpers(self):
        self.assertEqual(ats.extract_slug("lever", "https://jobs.lever.co/leadkart/abc"), "leadkart")
        self.assertTrue(ats.title_matches("SDR - Bangalore", ["SDR"]))
        self.assertFalse(ats.title_matches("SDRAM Engineer", ["SDR"]))


class TestLLMParsing(unittest.TestCase):
    def test_strips_code_fences(self):
        from radar import qualify
        self.assertEqual(qualify._parse_json('```json\n{"is_b2b": true}\n```'), {"is_b2b": True})


class TestModelChain(unittest.TestCase):
    """Groq: 'daily limit' on one model -> next model. All used up -> out_of_quota()."""

    def setUp(self):
        from radar import qualify
        self.q = qualify
        qualify._EXHAUSTED.clear()
        qualify._OUT_OF_QUOTA["done"] = False
        qualify._LLM_DISABLED["reason"] = ""
        qualify._BAD_KEYS.clear()
        self.settings = SimpleNamespace(llm_provider="groq", llm_key="k", llm_model_override="", my_offer="x",
                                        raw={"llm_models": ["big", "small"]})
        self.company = Company(name="Acme", description="We sell CRM software to banks")

    tearDown = setUp

    def _limit(self, *a, **kw):
        import requests
        resp = requests.Response()
        resp.status_code, resp.headers["retry-after"] = 429, "7200"
        raise requests.HTTPError(response=resp)

    def test_falls_back_to_next_model(self):
        used = []

        def fake(prompt, key, model, url):
            used.append(model)
            if model == "big":
                self._limit()
            return {"is_b2b": True}

        with mock.patch.object(self.q, "_openai_compatible", fake):
            self.assertEqual(self.q.ask_llm(self.company, self.settings), {"is_b2b": True})
            self.assertEqual(self.q.ask_llm(self.company, self.settings), {"is_b2b": True})
        self.assertEqual(used, ["big", "small", "small"])     # never asks the used-up model again
        self.assertFalse(self.q.out_of_quota())

    def test_all_used_up(self):
        with mock.patch.object(self.q, "_openai_compatible", self._limit):
            self.assertEqual(self.q.ask_llm(self.company, self.settings), {})
        self.assertTrue(self.q.out_of_quota())

    def test_paid_openai_after_free_groq(self):
        used = []

        def fake(prompt, key, model, url):
            used.append((key, model))
            if "groq" in url:
                self._limit()
            return {"is_b2b": True}

        s = SimpleNamespace(llm_provider="groq", llm_model_override="", my_offer="x",
                            raw={"llm_models": ["groq:a", "groq:b", "openai:gpt-6-luna"]},
                            key_for=lambda p: {"groq": "g", "openai": "o"}.get(p, ""))
        with mock.patch.object(self.q, "_openai_compatible", fake):
            self.assertEqual(self.q.ask_llm(self.company, s), {"is_b2b": True})
        self.assertEqual(used, [("g", "a"), ("g", "b"), ("o", "gpt-6-luna")])

    def test_steps_without_key_are_skipped(self):
        s = SimpleNamespace(llm_provider="groq", llm_model_override="",
                            raw={"llm_models": ["groq:a", "openai:b"]}, key_for=lambda p: "g" if p == "groq" else "")
        self.assertEqual(self.q.model_chain(s), [("groq", "a")])

    def test_long_text_is_trimmed(self):
        seen = {}
        self.company.description = "x" * 20000
        with mock.patch.object(self.q, "_openai_compatible",
                               lambda p, k, m, u: seen.setdefault("len", len(p)) and {}):
            self.q.ask_llm(self.company, self.settings)
        self.assertLess(seen["len"], len(self.q.PROMPT) + self.q.MAX_TEXT_CHARS + 1500)


class TestSearchAndMemory(unittest.TestCase):
    def test_boolean_search_is_one_search(self):
        from radar.config import Settings
        s = Settings(raw={"search_families": ["X"], "title_families": {"X": ["SDR", "Sales Development Representative"]},
                          "boolean_search": True})
        self.assertEqual(s.search_terms, ['"SDR" OR "Sales Development Representative"'])
        s.raw["boolean_search"] = False
        self.assertEqual(s.search_terms, ["SDR", "Sales Development Representative"])

    def test_curious_coder_boolean_url(self):
        body = linkedin_apify.build_input("curious_coder/linkedin-jobs-scraper", ['"SDR" OR "BDR"'], "India", 1, None)
        self.assertEqual(len(body["urls"]), 1)
        self.assertIn("keywords=%22SDR%22+OR+%22BDR%22", body["urls"][0])

    def test_free_mode_skips_jobs_we_already_have(self):
        def page(ids):
            return "".join(f'<li><div class="base-card" data-entity-urn="urn:li:jobPosting:{i}">'
                           f'<h3 class="base-search-card__title">SDR</h3>'
                           f'<h4 class="base-search-card__subtitle"><a href="#">Co{i}</a></h4></div></li>' for i in ids)
        pages = [page([1, 2]), page([3, 4]), page([5, 6]), page([7, 8])]
        calls = []

        def fake_get(url, params=None, **kw):
            calls.append(params["start"])
            return SimpleNamespace(status_code=200, text=pages[len(calls) - 1] if len(calls) <= len(pages) else "")

        with mock.patch.object(linkedin, "polite_get", fake_get):
            got = linkedin.search("SDR", "India", 1, seen={"3", "4", "5", "6"})
        self.assertEqual([c["job_id"] for c in got], ["1", "2", "7", "8"])   # new jobs AFTER old ones still found
        self.assertEqual(len(calls), 5)            # reads every page until LinkedIn has no more

    def test_apify_out_of_credit_falls_back_to_free_and_skips_seen(self):
        import radar.config as cfg
        radar_cli = load_script("radar")
        s = cfg.Settings(raw={"search_families": ["X"], "title_families": {"X": ["SDR", "BDR"]}, "boolean_search": True,
                              "sources": {"linkedin": True}, "linkedin_mode": "apify", "exclude_companies": []})
        free_jobs = [({"name": "Old Co"}, Job("SDR", "India", "u1", source="linkedin", job_id="1")),
                     ({"name": "New Co"}, Job("SDR", "India", "u2", source="linkedin", job_id="2"))]

        def no_credit(*a, **kw):
            raise linkedin_apify.ApifyUnavailable("402 not enough usage")

        seen_jobs = {"1": "2026-12-01"}
        with mock.patch("radar.sources.linkedin_apify.collect", no_credit), \
                mock.patch("radar.sources.linkedin.collect", lambda *a, **kw: list(free_jobs)) as _:
            got = radar_cli.gather(s, 1, seen_jobs=seen_jobs)
        self.assertEqual(sorted(c.name for c in got.values()), ["New Co"])
        self.assertIn("2", seen_jobs)

    def test_apify_stops_half_way_free_mode_fills_the_gap(self):
        import radar.config as cfg
        radar_cli = load_script("radar")
        s = cfg.Settings(raw={"search_families": ["X"], "title_families": {"X": ["SDR"]},
                              "sources": {"linkedin": True}, "linkedin_mode": "apify", "exclude_companies": []})
        apify_got = [({"name": "Page1 Co"}, Job("SDR", "India", "u1", source="linkedin", job_id="1"))]
        asked = {}

        def half_run(*a, **kw):
            raise linkedin_apify.ApifyUnavailable("status FAILED", partial=list(apify_got))

        def free(terms, loc, days, max_results=0, already_seen=None):
            asked["skip"] = set(already_seen)
            return [({"name": "Page5 Co"}, Job("SDR", "India", "u5", source="linkedin", job_id="5"))]

        with mock.patch("radar.sources.linkedin_apify.collect", half_run), \
                mock.patch("radar.sources.linkedin.collect", free):
            got = radar_cli.gather(s, 2, seen_jobs={})
        self.assertEqual(sorted(c.name for c in got.values()), ["Page1 Co", "Page5 Co"])
        self.assertIn("1", asked["skip"])          # free mode was told to skip what Apify already fetched


class FakeWS:
    """Tiny in-memory stand-in for a gspread worksheet."""

    def __init__(self, title, rows=None):
        self.title, self.id, self.rows, self.row_count, self.col_count = title, hash(title) % 1000, rows or [], 1000, 40

    def get_all_values(self):
        return [list(r) for r in self.rows]

    def col_values(self, n):
        vals = [r[n - 1] if len(r) >= n else "" for r in self.rows]
        while vals and not vals[-1]:
            vals.pop()
        return vals

    def update_cells(self, cells, **kw):
        for c in cells:
            r = self.rows[c.row - 1]
            r.extend([""] * (c.col - len(r)))
            r[c.col - 1] = c.value

    def row_values(self, n):
        return list(self.rows[n - 1]) if len(self.rows) >= n else []

    def update(self, values, start, **kw):
        letters = "".join(ch for ch in start if ch.isalpha())
        row = int("".join(ch for ch in start if ch.isdigit())) - 1
        col = 0
        for ch in letters:
            col = col * 26 + ord(ch) - 64
        col -= 1
        while len(self.rows) < row + len(values):
            self.rows.append([])
        for i, v in enumerate(values):
            r = self.rows[row + i]
            r.extend([""] * (col + len(v) - len(r)))
            r[col:col + len(v)] = list(v)

    def batch_clear(self, ranges):
        first = int("".join(ch for ch in ranges[0].split(":")[0] if ch.isdigit()) or 1) - 1
        self.rows = self.rows[:first]

    def add_rows(self, n):
        self.row_count += n

    def add_cols(self, n):
        self.col_count += n

    def get_all_records(self, expected_headers=None):
        head = self.rows[0]
        return [dict(zip(head, r)) for r in self.rows[1:]]


class FakeBook:
    def __init__(self, tabs):
        self.tabs, self.requests = tabs, []

    def worksheet(self, title):
        import gspread
        if title not in self.tabs:
            raise gspread.WorksheetNotFound(title)
        return self.tabs[title]

    def add_worksheet(self, title, rows, cols):
        self.tabs[title] = FakeWS(title)
        return self.tabs[title]

    def batch_update(self, body):
        self.requests += body["requests"]


class TestSheetStore(unittest.TestCase):
    def _open(self, book):
        from radar import store as st
        fake_gs = SimpleNamespace(service_account=lambda filename: SimpleNamespace(open_by_key=lambda k: book),
                                  WorksheetNotFound=__import__("gspread").WorksheetNotFound,
                                  Cell=lambda row, col, value: SimpleNamespace(row=row, col=col, value=value))
        with mock.patch.dict(sys.modules, {"gspread": fake_gs}):
            return st.SheetStore("id", "creds.json")

    def test_your_layout_is_kept(self):
        """You moved columns around: the code never reorders them, adds missing ones at the right,
        and writes new rows by column NAME."""
        mine = ["Company", "Score", "Key", "Find email", "Email"]
        leads = FakeWS("Leads", [list(mine), ["Acme", "80", "acme", "TRUE", ""],
                                 ["Beta", "60", "beta", "FALSE", "b@beta.com"]])
        book = FakeBook({"Leads": leads})
        store = self._open(book)
        head = leads.get_all_values()[0]
        self.assertEqual(head[:5], mine)                                  # your order untouched
        self.assertIn("Posted", head[5:])                                  # new columns at the far right
        self.assertEqual(leads.get_all_values()[2][4], "b@beta.com")      # old data where it was
        self.assertTrue(leads.get_all_values()[1][head.index("Posted")].startswith("=LET("))
        self.assertFalse(any("setBasicFilter" in r for r in book.requests))   # your filter/sort not reset
        store.append([{"Key": "gamma", "Company": "Gamma", "Score": 70}])
        new = dict(zip(head, leads.get_all_values()[3]))
        self.assertEqual((new["Company"], new["Score"], new["Key"]), ("Gamma", 70, "gamma"))
        self.assertEqual(store.keys(), {"acme", "beta", "gamma"})
        store.update(4, {"Email": "g@gamma.com"})
        self.assertEqual(dict(zip(head, leads.get_all_values()[3]))["Email"], "g@gamma.com")

    def test_replace_leads(self):
        from radar.store import COLUMNS
        book = FakeBook({})
        store = self._open(book)
        store.append([{"Key": "a", "Company": "A"}, {"Key": "b", "Company": "B"}, {"Key": "c", "Company": "C"}])
        rows = store.all_leads()
        store.replace_leads([r for r in rows if r["Key"] != "b"])
        self.assertEqual([r["Company"] for r in store.all_leads()], ["A", "C"])
        self.assertEqual(store.ws.get_all_values()[0], COLUMNS)
        self.assertTrue(store.all_leads()[0]["Posted"].startswith("=LET("))

    def test_job_memory_and_waiting_list(self):
        book = FakeBook({})
        store = self._open(book)
        store.add_seen_jobs({"1": "2026-12-10", "2": "2026-12-11"})
        self.assertEqual(store.seen_jobs(), {"1": "2026-12-10", "2": "2026-12-11"})
        store.set_pending([{"name": "Acme", "jobs": []}])
        self.assertEqual(store.pending(), [{"name": "Acme", "jobs": []}])
        store.set_pending([])
        self.assertEqual(store.pending(), [])


class TestBlocks(unittest.TestCase):
    def setUp(self):
        linkedin._BLOCKED["reason"] = ""

    tearDown = setUp

    def test_signin_wall_stops_free_mode(self):
        wall = SimpleNamespace(status_code=200, url="https://www.linkedin.com/authwall?x", text="<html>Sign in</html>")
        with mock.patch.object(linkedin, "polite_get", lambda *a, **kw: wall):
            got = linkedin.collect(["SDR", "BDR"], "India", 1)
        self.assertEqual(got, [])
        self.assertTrue(linkedin.blocked())
        self.assertEqual(linkedin.job_description("123"), "")        # no more LinkedIn calls this run

    def test_normal_empty_page_is_not_a_block(self):
        empty = SimpleNamespace(status_code=200, url="https://www.linkedin.com/jobs-guest/x", text="")
        with mock.patch.object(linkedin, "polite_get", lambda *a, **kw: empty):
            linkedin.collect(["SDR"], "India", 1)
        self.assertEqual(linkedin.blocked(), "")

    def test_ats_ors_titles_into_few_searches(self):
        queries = []
        with mock.patch.object(ats, "google", lambda q, k, num=100: queries.append(q) or []):
            ats.collect(["A", "B", "C", "D", "E"], "India", "key", [])
        self.assertEqual(len(queries), 4 * 2)        # 4 job-board sites x 2 groups of titles
        self.assertIn('("A" OR "B" OR "C" OR "D")', queries[0])


class TestApifyNetwork(unittest.TestCase):
    def test_waits_out_an_internet_blip(self):
        import requests
        calls = []

        def flaky(method, url, **kw):
            calls.append(method)
            if len(calls) < 3:
                raise requests.exceptions.ConnectionError("NameResolutionError: getaddrinfo failed")
            return SimpleNamespace(raise_for_status=lambda: None, json=lambda: {"data": {"status": "RUNNING"}})

        with mock.patch.object(linkedin_apify.SESSION, "request", flaky), \
                mock.patch.object(linkedin_apify.time, "sleep", lambda s: None):
            got = linkedin_apify._request("GET", "/actor-runs/x", "tok")
        self.assertEqual(got["data"]["status"], "RUNNING")
        self.assertEqual(len(calls), 3)

    def test_never_starts_a_run_twice(self):
        import requests

        def dropped(method, url, **kw):
            raise requests.exceptions.ConnectionError("RemoteDisconnected")   # request may have reached Apify

        with mock.patch.object(linkedin_apify.SESSION, "request", dropped):
            with self.assertRaises(requests.exceptions.ConnectionError):
                linkedin_apify._request("POST", "/acts/x/runs", "tok")


class TestPlaces(unittest.TestCase):
    def test_city_aliases(self):
        from radar.config import Settings
        s = Settings(raw={"locations": ["Gurugram, Haryana, India", "Mohali, Punjab, India"]})
        self.assertIn("gurgaon", s.place_words)
        self.assertIn("sahibzada ajit singh nagar", s.place_words)
        self.assertEqual(Settings(raw={"location": "India"}).locations, ["India"])

    def test_apify_one_link_per_title_and_city(self):
        body = linkedin_apify.build_input("curious_coder/linkedin-jobs-scraper", ['"SDR" OR "BDR"'],
                                          ["Gurugram, Haryana, India", "Delhi, India"], 2, None)
        self.assertEqual(len(body["urls"]), 2)
        self.assertIn("Gurugram", body["urls"][0])

    def test_job_board_location_match(self):
        words = ["gurugram", "gurgaon", "delhi"]
        self.assertTrue(ats.location_matches("Gurgaon, Haryana", words))
        self.assertTrue(ats.location_matches("Remote", words))
        self.assertFalse(ats.location_matches("Bengaluru", words))


class TestTitleFilter(unittest.TestCase):
    def test_description_only_matches_are_dropped(self):
        import radar.config as cfg
        radar_cli = load_script("radar")
        s = cfg.Settings(raw={"search_families": ["X"], "title_families": {"X": ["SDR", "Sales Development Representative"]},
                              "sources": {"linkedin": True}, "linkedin_mode": "apify", "exclude_companies": []})
        jobs = [({"name": "SaaS Co"}, Job("SDR - Gurugram", "India", "u1", source="linkedin", job_id="1")),
                ({"name": "Plywood Co"}, Job("Field Sales Officer", "India", "u2", source="linkedin", job_id="2"))]
        with mock.patch("radar.sources.linkedin_apify.collect", lambda *a, **kw: list(jobs)):
            got = radar_cli.gather(s, 30, seen_jobs={})
        self.assertEqual([c.name for c in got.values()], ["SaaS Co"])


class TestOddAIAnswers(unittest.TestCase):
    def test_list_answer_does_not_crash(self):
        from radar import qualify
        self.assertEqual(qualify._parse_json('[{"is_b2b": true}]'), {"is_b2b": True})
        self.assertEqual(qualify._parse_json('["x"]'), {})
        c = Company(name="Acme")
        qualify.apply_verdict(c, ["weird"])
        self.assertIsNone(c.is_b2b)


class TestNames(unittest.TestCase):
    def test_strips_stray_quotes(self):
        self.assertEqual(contacts.parse_linkedin_title("'Sudarshan Rai - Chief Executive Officer - Pharmizza | LinkedIn"),
                         ("Sudarshan Rai", "Chief Executive Officer"))


class TestPersonaWaterfall(unittest.TestCase):
    def test_small_company_prefers_founder_then_sales_head(self):
        c = Company(name="LeadKart", size=40)
        with mock.patch("radar.contacts.google", fake_google):
            contacts.find_contacts(c, CONFIG, "key")
        self.assertEqual(c.primary.name, "Rohan Mehta")          # founder beats head of sales at <50
        self.assertEqual(c.primary.persona, "founder")
        self.assertEqual(c.backup.name, "Asha Rao")

    def test_big_company_prefers_sales_head(self):
        c = Company(name="LeadKart", size=400)
        with mock.patch("radar.contacts.google", fake_google):
            contacts.find_contacts(c, CONFIG, "key")
        self.assertEqual(c.primary.name, "Asha Rao")


class TestScoring(unittest.TestCase):
    def test_hot_lead(self):
        recent = (date.today() - timedelta(days=2)).isoformat()
        c = Company(name="X", size=60, is_b2b=True, sales_led=True, linkedin_url="u",
                    jobs=[Job("SDR", "India", "u", posted=recent)] * 3)
        c.primary = contacts.Contact("A", "CEO", "l", "ceo")
        self.assertEqual(scoring.intent_score(c), 35)            # 3 jobs (30) + fresh (5)
        self.assertEqual(scoring.fit_score(c, 10, 500), 40)
        self.assertEqual(scoring.reach_score(c), 16)

    def test_unknowns_get_half_credit(self):
        c = Company(name="Y", jobs=[Job("SDR", "India", "u")])
        self.assertEqual(scoring.fit_score(c, 10, 500), 7 + 7 + 5)


class TestEmailWaterfall(unittest.TestCase):
    def settings(self, hunter=""):
        return SimpleNamespace(hunter_key=hunter, apollo_key="", serper_key="key")

    def test_learns_pattern_from_web(self):
        with mock.patch("radar.emails.google", fake_google), mock.patch("radar.emails.has_mx", lambda d: True):
            r = emails.find_email("Rohan Mehta", "leadkart.com", self.settings())
        self.assertEqual(r.email, "rohan.mehta@leadkart.com")
        self.assertEqual(r.confidence, "likely")

    def test_verifier_picks_the_accepted_pattern(self):
        verdicts = {"rohan.mehta@leadkart.com": "invalid", "rohan@leadkart.com": "valid"}
        with mock.patch("radar.emails.google", fake_google), mock.patch("radar.emails.has_mx", lambda d: True), \
                mock.patch("radar.emails.hunter_find", lambda *a: emails.EmailResult()), \
                mock.patch("radar.emails.hunter_verify", lambda e, k: verdicts.get(e, "invalid")):
            r = emails.find_email("Rohan Mehta", "leadkart.com", self.settings(hunter="k"))
        self.assertEqual((r.email, r.confidence), ("rohan@leadkart.com", "verified"))

    def test_no_mail_server_stops_early(self):
        with mock.patch("radar.emails.has_mx", lambda d: False):
            r = emails.find_email("Rohan Mehta", "deadco.com", self.settings())
        self.assertEqual(r.email, "")


class TestEndToEnd(unittest.TestCase):
    """radar.py twice (2nd run must add nothing), then tick a row and run enrich.py."""

    def test_two_runs_then_enrich(self):
        jobs = [
            ({"name": "LeadKart", "linkedin_url": "https://in.linkedin.com/company/leadkart",
              "poster_name": "Asha Rao", "poster_title": "Head of Sales", "poster_url": "https://in.linkedin.com/in/asha"},
             Job("SDR", "Bengaluru, India", "https://in.linkedin.com/jobs/view/1", posted=date.today().isoformat(), source="linkedin", job_id="1")),
            ({"name": "LeadKart Pvt Ltd", "linkedin_url": ""},
             Job("BDR", "Bengaluru, India", "https://in.linkedin.com/jobs/view/2", source="linkedin", job_id="2")),
            ({"name": "Jobgether", "linkedin_url": ""}, Job("SDR", "India", "u3", source="linkedin")),
            ({"name": "TalentBridge Staffing", "linkedin_url": ""}, Job("SDR", "India", "u4", source="linkedin", job_id="4")),
        ]
        verdicts = {
            "LeadKart": {"is_b2b": True, "sales_led": True, "is_staffing": False, "est_employees": 40,
                         "what_they_do": "WhatsApp marketing SaaS", "fit_reason": "Building SDR team",
                         "sells_to": "D2C brands in India", "where_we_help": "Feed new SDRs signal-based lead lists"},
            "TalentBridge Staffing": {"is_staffing": True},
        }
        with tempfile.TemporaryDirectory() as tmp:
            store = CsvStore(os.path.join(tmp, "leads.csv"))
            radar_cli = load_script("radar")
            enrich_cli = load_script("enrich")
            patches = [
                mock.patch.object(radar_cli, "open_store", lambda s: store),
                mock.patch.object(enrich_cli, "open_store", lambda s: store),
                mock.patch("radar.sources.linkedin.collect", lambda *a, **kw: list(jobs)),
                mock.patch("radar.sources.linkedin_apify.collect", lambda *a, **kw: list(jobs)),
                mock.patch("radar.sources.linkedin.job_description", lambda jid: "B2B SaaS hiring SDRs"),
                mock.patch("radar.qualify.ask_llm", lambda c, s: verdicts.get(c.name, {})),
                mock.patch("radar.sources.ats.google", fake_google),
                mock.patch("radar.sources.yc.get_json", lambda url: []),
                mock.patch("radar.qualify.google", fake_google),
                mock.patch("radar.contacts.google", fake_google),
                mock.patch("radar.emails.google", fake_google),
                mock.patch("radar.emails.has_mx", lambda d: True),
                mock.patch.dict(os.environ, {"SERPER_API_KEY": "k", "GROQ_API_KEY": "k"}),
                mock.patch.object(sys, "argv", ["radar.py", "--config", os.path.join(ROOT, "config.yaml")]),
            ]
            for p in patches:
                p.start()
            try:
                self.assertEqual(radar_cli.main(), 0)
                rows = read_rows(store.path)
                self.assertEqual([r["Company"] for r in rows], ["LeadKart"])        # merged, staffing + aggregator gone
                self.assertEqual(rows[0]["Signal"], "Hiring 2: BDR, SDR")
                self.assertEqual(rows[0]["Primary name"], "Rohan Mehta")
                self.assertEqual(rows[0]["Job poster name"], "Asha Rao")
                self.assertEqual(rows[0]["Where I can help"], "Feed new SDRs signal-based lead lists")
                self.assertEqual(rows[0]["Sells to"], "D2C brands in India")
                self.assertEqual(rows[0]["Email"], "")                                # stage 1 never fills email

                self.assertEqual(radar_cli.main(), 0)                                 # day 2
                self.assertEqual(len(read_rows(store.path)), 1)

                rows[0]["Find email"] = "TRUE"                                        # user ticks the box
                store._write(rows)
                sys.argv = ["enrich.py", "--config", os.path.join(ROOT, "config.yaml")]
                self.assertEqual(enrich_cli.main(), 0)
                row = read_rows(store.path)[0]
                self.assertEqual(row["Email"], "rohan.mehta@leadkart.com")
                self.assertEqual(row["Find email"], "FALSE")
                self.assertEqual(row["Website"], "https://www.leadkart.com")
            finally:
                mock.patch.stopall()


    def test_ai_runs_out_then_next_run_continues(self):
        jobs = [({"name": n, "linkedin_url": "", "description": "B2B SaaS", "size": 40},
                 Job("SDR", "India", f"u{i}", posted=date.today().isoformat(), source="linkedin", job_id=str(i)))
                for i, n in enumerate(["Alpha", "Beta", "Gamma"])]
        ok = {"is_b2b": True, "sales_led": True, "is_staffing": False}
        quota = {"left": 1}

        def fake_llm(c, s):
            if quota["left"] <= 0:
                return {}
            quota["left"] -= 1
            return ok

        with tempfile.TemporaryDirectory() as tmp:
            store = CsvStore(os.path.join(tmp, "leads.csv"))
            radar_cli = load_script("radar")
            pending = os.path.join(tmp, "pending.json")
            patches = [
                mock.patch.object(radar_cli, "open_store", lambda s: store),
                mock.patch("radar.sources.linkedin_apify.collect", lambda *a, **kw: list(jobs)),
                mock.patch("radar.qualify.ask_llm", fake_llm),
                mock.patch("radar.qualify.out_of_quota", lambda: quota["left"] <= 0 and quota.get("tried", False)),
                mock.patch("radar.sources.ats.google", fake_google),
                mock.patch("radar.sources.yc.get_json", lambda url: []),
                mock.patch("radar.contacts.google", fake_google),
                mock.patch.dict(os.environ, {"SERPER_API_KEY": "k", "GROQ_API_KEY": "k"}),
                mock.patch.object(sys, "argv", ["radar.py", "--config", os.path.join(ROOT, "config.yaml")]),
            ]
            for p in patches:
                p.start()
            try:
                orig = fake_llm

                def llm(c, s):                     # second call finds the AI used up
                    if quota["left"] <= 0:
                        quota["tried"] = True
                    return orig(c, s)

                with mock.patch("radar.qualify.ask_llm", llm):
                    radar_cli.main()
                self.assertEqual(len(read_rows(store.path)), 1)          # Alpha checked and saved
                self.assertTrue(os.path.exists(pending))                  # Beta + Gamma parked

                quota.update(left=5, tried=False)                         # next day: fresh allowance
                with mock.patch("radar.sources.linkedin_apify.collect", lambda *a, **kw: []), \
                        mock.patch("radar.qualify.ask_llm", llm):
                    radar_cli.main()
                self.assertEqual(sorted(r["Company"] for r in read_rows(store.path)), ["Alpha", "Beta", "Gamma"])
            finally:
                mock.patch.stopall()


if __name__ == "__main__":
    unittest.main()


class TestGtmFit(unittest.TestCase):
    """The AI's 0-10 gtm_fit drives Fit, and low fit / consumer / staffing get skipped."""

    def setUp(self):
        from radar import qualify, scoring
        from radar.models import Company
        self.q, self.sc, self.Company = qualify, scoring, Company

    def test_fit_uses_gtm_fit(self):
        c = self.Company("Plywood Co")
        self.q.apply_verdict(c, {"is_b2b": True, "sales_led": True, "gtm_fit": "5", "category": "plywood maker"})
        self.assertEqual(c.gtm_fit, 5)
        self.assertEqual(self.sc.fit_score(c, 10, 500), 5 * 3 + 5)      # size unknown = 5
        c.size = 50
        self.assertEqual(self.sc.fit_score(c, 10, 500), 25)

    def test_odd_gtm_values(self):
        for raw, want in [(7.6, 8), ("x", None), (None, None), (15, 10), (-2, 0)]:
            c = self.Company("A")
            self.q.apply_verdict(c, {"gtm_fit": raw})
            self.assertEqual(c.gtm_fit, want)

    def test_no_gtm_fit_falls_back_to_yes_no(self):
        c = self.Company("A", size=50)
        self.q.apply_verdict(c, {"is_b2b": True, "sales_led": True})
        self.assertEqual(self.sc.fit_score(c, 10, 500), 40)

    def test_prompt_formats(self):
        text = self.q.PROMPT.format(name="N", signal="SDR", text="T", offer="O")
        self.assertIn("gtm_fit", text)

    def test_skip_rules(self):
        radar_cli = load_script("radar")
        from radar.models import Job
        s = SimpleNamespace(size_min=10, size_max=500, min_score=60, min_gtm_fit=6, raw={}, serper_key="")
        verdicts = {"Plywood": {"is_b2b": True, "sales_led": True, "gtm_fit": 5},
                    "Courses": {"is_consumer": True, "gtm_fit": 1, "category": "edtech"},
                    "Staff": {"is_staffing": True, "gtm_fit": 0},
                    "SaaS": {"is_b2b": True, "sales_led": True, "gtm_fit": 9}}
        batch = [self.Company(n, jobs=[Job("SDR", "India", "u")]) for n in verdicts]
        with mock.patch.object(radar_cli, "describe", lambda c, s: None), \
             mock.patch("radar.qualify.ask_llm", lambda c, s: verdicts[c.name]), \
             mock.patch.object(radar_cli, "find_people", lambda keep, s, skipped: keep):
            leads, skipped, left = radar_cli.process(batch, s)
        self.assertEqual([c.name for c in leads], ["SaaS"])
        reasons = {c.name: why for c, why in skipped}
        self.assertIn("low GTM fit 5/10", reasons["Plywood"])
        self.assertIn("consumers", reasons["Courses"])
        self.assertIn("staffing", reasons["Staff"])


class TestPosted(unittest.TestCase):
    def test_ago_text(self):
        from radar.store import posted_ago
        t = date(2026, 12, 12)
        cases = {"2026-12-12": "today", "2026-12-11": "1 day ago", "2026-12-02": "10 days ago",
                 "2026-11-05": "1 month ago", "2026-09-01": "3 months ago", "2025-10-01": "1 year ago",
                 "2023-01-01": "3 years ago", "": "", "junk": ""}
        for d, want in cases.items():
            self.assertEqual(posted_ago(d, t), want, d)

    def test_csv_gets_text(self):
        with tempfile.TemporaryDirectory() as tmp:
            st = CsvStore(os.path.join(tmp, "leads.csv"))
            st.append([{"Key": "a", "Company": "A", "Newest post": date.today().isoformat()}])
            with open(os.path.join(tmp, "leads.csv"), newline="", encoding="utf-8") as f:
                self.assertEqual(next(csv.DictReader(f))["Posted"], "today")


class TestApiQuirks(unittest.TestCase):
    """OpenAI GPT-6 refuses temperature; Serper refuses num>10. Neither may kill a run."""

    def test_openai_rejected_setting_retries_not_skipped(self):
        from radar import qualify
        sent = []

        def fake_post(url, timeout, headers, json):
            sent.append(json)
            if "temperature" in json or len(sent) == 1:
                return SimpleNamespace(status_code=400, text='{"error":{"message":"Unsupported parameter: '
                                       "'temperature' is not supported with this model.\"}}",
                                       raise_for_status=lambda: None)
            return SimpleNamespace(status_code=200, text="ok", raise_for_status=lambda: None,
                                   json=lambda: {"choices": [{"message": {"content": '{"gtm_fit": 8}'}}]})
        with mock.patch.object(qualify.SESSION, "post", fake_post):
            got = qualify._openai_compatible("p", "k", "gpt-6-luna", qualify.PROVIDERS["openai"])
        self.assertEqual(got, {"gtm_fit": 8})
        self.assertNotIn("temperature", sent[0])           # never sent to OpenAI in the first place

    def test_model_missing(self):
        from radar.qualify import _model_missing
        self.assertTrue(_model_missing('{"error":{"code":"model_not_found"}}'))
        self.assertFalse(_model_missing("'temperature' is not supported with this model"))

    def test_serper_pages_of_ten(self):
        from radar import search
        bodies = []

        def fake_post(url, headers, json, timeout):
            bodies.append(json)
            n = 10 if json.get("page", 1) < 3 else 4
            return SimpleNamespace(status_code=200, text="", json=lambda: {"organic": [{"link": "x"}] * n})
        with mock.patch.object(search.SESSION, "post", fake_post):
            got = search.google("q", "k", num=30)
        self.assertEqual(len(got), 24)
        self.assertTrue(all(b["num"] == 10 for b in bodies))
        self.assertEqual([b.get("page", 1) for b in bodies], [1, 2, 3])


class TestRecheck(unittest.TestCase):
    """Old leads: bad ones move to Skipped, good ones get GTM fit filled, new-style rows untouched."""

    def test_recheck_csv(self):
        rows = [
            {"Key": "plywood", "Company": "Plywood", "Signal": "Hiring 1: Sales Development Representative",
             "Intent": "15", "Reach": "20", "Size": "50", "Score": "75", "Fit": "40"},
            {"Key": "voice", "Company": "VoiceCo", "Signal": "Hiring 2: Advertising Sales Rep - Voice",
             "Intent": "22", "Reach": "20", "Score": "80"},
            {"Key": "saas", "Company": "SaaS", "Signal": "Hiring 2: SDR, BDR", "Intent": "22", "Reach": "16",
             "Size": "40", "Score": "70", "Email": "a@saas.com"},
            {"Key": "new", "Company": "New", "GTM fit": "9", "Score": "70"},
        ]
        verdicts = {"Plywood": {"is_b2b": True, "sales_led": True, "gtm_fit": 5},
                    "SaaS": {"is_b2b": True, "sales_led": True, "gtm_fit": 9, "category": "B2B SaaS"},
                    "VoiceCo": {"is_b2b": True, "gtm_fit": 7, "sales_role": False}}
        with tempfile.TemporaryDirectory() as tmp:
            store = CsvStore(os.path.join(tmp, "leads.csv"))
            store.append(rows)
            rc = load_script("recheck")
            cwd = os.getcwd()
            os.chdir(tmp)
            try:
                with mock.patch.object(rc, "open_store", lambda s: store), \
                     mock.patch("radar.qualify.ask_llm", lambda c, s: verdicts[c.name]), \
                     mock.patch("radar.qualify.describe", lambda c, s: None), \
                     mock.patch.dict(os.environ, {"OPENAI_API_KEY": "k"}), \
                     mock.patch.object(sys, "argv", ["recheck.py", "--config", os.path.join(ROOT, "config.yaml")]):
                    self.assertEqual(rc.main(), 0)
                self.assertTrue(glob.glob(os.path.join(tmp, "output", "leads_backup_*.csv")))
            finally:
                os.chdir(cwd)
            left = {r["Key"]: r for r in store.all_leads()}
            self.assertEqual(set(left), {"saas", "new"})
            self.assertEqual(left["saas"]["GTM fit"], "9")
            self.assertEqual(left["saas"]["Score"], str(22 + 9 * 3 + 10 + 16))
            self.assertEqual(left["saas"]["Email"], "a@saas.com")          # nothing else lost
            with open(store.skipped_path, newline="", encoding="utf-8") as f:
                reasons = {r["Key"]: r["Reason"] for r in csv.DictReader(f)}
            self.assertIn("low GTM fit 5/10", reasons["plywood"])
            self.assertIn("isn't an outbound sales role", reasons["voice"])


class TestRestore(unittest.TestCase):
    def test_restore_title_skips(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = CsvStore(os.path.join(tmp, "leads.csv"))
            store.append([{"Key": "keep", "Company": "Keep", "GTM fit": "9"}])
            store.skip([{"Key": "appwrk", "Company": "APPWRK", "Reason": "job title not in your list (BDE)"},
                        {"Key": "big", "Company": "Big", "Reason": "size 5000 outside 10-500"}])
            os.makedirs(os.path.join(tmp, "output"))
            with open(os.path.join(tmp, "output", "leads_backup_20261212_043000.csv"), "w", newline="",
                      encoding="utf-8") as f:
                w = csv.DictWriter(f, fieldnames=["Key", "Company", "Signal", "Intent", "Reach", "Size", "Email"])
                w.writeheader()
                w.writerow({"Key": "appwrk", "Company": "APPWRK", "Signal": "Hiring 1: Business Development Executive",
                            "Intent": "20", "Reach": "20", "Size": "100", "Email": "x@appwrk.com"})
            rc = load_script("recheck")
            cwd = os.getcwd()
            os.chdir(tmp)
            try:
                s = SimpleNamespace(titles=["Business Development Executive"], size_min=10, size_max=500,
                                    title_ok=lambda t: True,
                                    min_gtm_fit=6, min_score=55)
                with mock.patch.object(rc, "open_store", lambda s: store), \
                     mock.patch.object(rc.config, "load", lambda p: s), \
                     mock.patch("radar.qualify.ask_llm", lambda c, s: {"gtm_fit": 9, "is_b2b": True}), \
                     mock.patch("radar.qualify.out_of_quota", lambda: False), \
                     mock.patch("radar.qualify.describe", lambda c, s: None), \
                     mock.patch.object(sys, "argv", ["recheck.py", "--restore"]):
                    self.assertEqual(rc.main(), 0)
            finally:
                os.chdir(cwd)
            leads = {r["Key"]: r for r in store.all_leads()}
            self.assertEqual(set(leads), {"keep", "appwrk"})
            self.assertEqual(leads["appwrk"]["Email"], "x@appwrk.com")
            self.assertEqual(leads["appwrk"]["GTM fit"], "9")
            self.assertEqual([r["Key"] for r in store.all_skipped()], ["big"])


class TestTitleModes(unittest.TestCase):
    def _s(self, mode):
        from radar.config import Settings
        st = Settings.__new__(Settings)
        st.raw = {"title_must_match": mode, "search_families": ["SDR"], "title_families": {"SDR": ["SDR", "BDR"]},
                  "title_keywords": ["Business Development", "Sales"]}
        return st

    def test_modes(self):
        loose, strict, off = self._s("loose"), self._s(True), self._s(False)
        self.assertTrue(loose.title_ok("Business Development Executive - SaaS"))
        self.assertFalse(strict.title_ok("Business Development Executive - SaaS"))
        self.assertFalse(loose.title_ok("Accountant"))
        self.assertTrue(off.title_ok("Accountant"))
        self.assertTrue(strict.title_ok("SDR - Gurugram"))

    def test_ai_says_not_a_sales_role(self):
        radar_cli = load_script("radar")
        s = SimpleNamespace(size_min=10, size_max=500, min_score=55, min_gtm_fit=6, raw={}, serper_key="")
        batch = [Company("Voice BPO-ish", jobs=[Job("Advertising Sales Rep - Voice", "India", "u")])]
        with mock.patch.object(radar_cli, "describe", lambda c, s: None), \
             mock.patch("radar.qualify.ask_llm", lambda c, s: {"gtm_fit": 8, "sales_role": False}), \
             mock.patch.object(radar_cli, "find_people", lambda keep, s, skipped: keep):
            leads, skipped, _ = radar_cli.process(batch, s)
        self.assertEqual(leads, [])
        self.assertIn("isn't an outbound sales role", skipped[0][1])
