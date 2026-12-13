"""Offline tests: no API keys or network needed.   Run:  python -m unittest -v

Every outside call (Apify, the AI, Google Sheets, Serper) is replaced with a fake that returns known data,
so we test OUR logic: job parsing, dedupe, scoring, who gets picked as the contact, and the failure paths.
"""

import importlib.util
import json
import os
import unittest
from datetime import date, timedelta
from types import SimpleNamespace
from unittest import mock

from radar import apify, config, contacts, jobs, qualify, scoring
from radar.apify import ApifyError
from radar.models import Company, Contact, Job, company_key

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

RAW = {
    "locations": ["Delhi, India"], "search_families": ["SDR"],
    "title_families": {"SDR": ["Sales Development Representative", "SDR", "BDR"]},
    "title_must_match": "loose", "title_keywords": ["Sales", "Business Development"],
    "exclude_companies": ["randstad"], "company_size": {"min": 10, "max": 500}, "min_score": 55, "min_gtm_fit": 6,
    "my_offer": "I build sales automations.", "ideal_customer": "B2B software companies.",
    "skip_if": ["Staffing firms", "Consumer brands"], "job_must_be": "Winning new business customers.",
    "llm": {"model": "m", "base_url": "https://llm.test/v1", "reasoning_effort": ""},
    "contacts": {"actor": "x/y", "per_company": 4, "roles": ["founder", "cxo"]},
    "persona_brackets": [{"max_size": 50, "order": ["founder", "ceo", "head_sales"]},
                         {"max_size": 99999, "order": ["head_sales", "revops"]}],
    "persona_keywords": {"founder": ["founder", "co-founder"], "ceo": ["ceo"], "head_sales": ["head of sales", "vp sales"],
                         "revops": ["revenue operations"], "hr": ["human resources", "hr"], "talent": ["recruiter"]},
    "reach_points": {"founder": 20, "ceo": 20, "head_sales": 18, "revops": 14, "other": 8, "hr": 0, "talent": 0,
                     "backup_bonus": 2},
}


def settings(**over):
    return config.Settings(raw={**RAW, **over}, serper_key="", apify_token="tok", llm_key="key",
                           sheet_id="sheet", google_creds="c.json")


def load_script(name):
    spec = importlib.util.spec_from_file_location(f"{name}_cli", os.path.join(ROOT, f"{name}.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class FakeStore:
    """In-memory stand-in for SheetStore: same three methods radar.py uses."""
    def __init__(self, known=()):
        self.known, self.leads, self.skipped = set(known), [], []

    def keys(self):
        return set(self.known)

    def append(self, rows):
        self.leads += rows
        self.known |= {r["Key"] for r in rows}

    def skip(self, rows):
        self.skipped += rows
        self.known |= {r["Key"] for r in rows}


def apify_row(i, company="LeadKart", title="Sales Development Representative", size=40, **extra):
    return {"id": str(4100 + i), "link": f"https://linkedin.com/jobs/view/{4100 + i}?trk=x", "title": title,
            "location": "Delhi", "postedAt": date.today().isoformat(), "descriptionText": "Book demos.",
            "companyName": company, "companyLinkedinUrl": "https://linkedin.com/company/x?y=1",
            "companyWebsite": "https://leadkart.io", "companyEmployeesCount": size,
            "companyDescription": "LeadKart sells sales software to businesses.", "industries": ["Software"], **extra}


class NamesAndTitles(unittest.TestCase):
    def test_company_key_ignores_suffixes_and_punctuation(self):
        self.assertEqual(company_key("LeadKart Pvt. Ltd."), company_key("leadkart"))
        self.assertEqual(company_key("Acme & Sons LLP"), "acmesons")

    def test_title_matches_whole_phrases(self):
        self.assertTrue(config.title_matches("SDR - Bangalore", ["SDR"]))
        self.assertFalse(config.title_matches("SDRAM Engineer", ["SDR"]))

    def test_title_ok_modes(self):
        self.assertTrue(settings().title_ok("Inside Sales Executive"))            # loose: 'Sales' keyword
        self.assertFalse(settings().title_ok("Accountant"))
        self.assertFalse(settings(title_must_match="true").title_ok("Inside Sales Executive"))
        self.assertTrue(settings(title_must_match="false").title_ok("Accountant"))

    def test_boolean_search_one_query(self):
        self.assertEqual(settings(boolean_search=True).search_terms_for(30),
                         ['"Sales Development Representative" OR "SDR" OR "BDR"'])
        self.assertEqual(len(settings(boolean_search=False).search_terms_for(30)), 3)


class JobsFromApify(unittest.TestCase):
    def test_to_job_maps_company_about_and_industries(self):
        info, job = jobs.to_job(apify_row(1, jobPosterName="Asha", jobPosterTitle="Head of Sales"))
        self.assertEqual((job.job_id, job.url), ("4101", "https://linkedin.com/jobs/view/4101"))
        self.assertEqual(info["about"], "LeadKart sells sales software to businesses.")
        self.assertEqual(info["industries"], "Software")
        self.assertEqual((info["size"], info["poster_name"]), (40, "Asha"))
        self.assertEqual(info["linkedin_url"], "https://linkedin.com/company/x")

    def test_rows_without_company_or_title_are_dropped(self):
        self.assertIsNone(jobs.to_job({"title": "SDR"}))
        self.assertIsNone(jobs.to_job({"companyName": "X"}))

    def test_old_and_duplicate_jobs_dropped(self):
        old = apify_row(2, postedAt=(date.today() - timedelta(days=40)).isoformat())
        got = jobs.to_jobs([apify_row(1), apify_row(1), old], days=30)
        self.assertEqual(len(got), 1)

    def test_build_input_one_link_per_title_and_city(self):
        body = jobs.build_input(["SDR", "BDR"], ["Delhi, India", "Pune, India"], 2, 25)
        self.assertEqual(len(body["urls"]), 4)
        self.assertIn("f_TPR=r172800", body["urls"][0])
        self.assertEqual((body["limitPerSource"], body["scrapeCompany"]), (25, True))

    def _run(self, status, items):
        responses = {"POST": {"data": {"id": "r1", "status": "RUNNING"}},
                     "GET": {"data": {"id": "r1", "status": status, "defaultDatasetId": "d1"}}}

        def fake(method, path, token, **kw):
            return items if "/datasets/" in path else responses[method]
        with mock.patch.object(apify, "request", fake), mock.patch.object(jobs, "POLL_SECONDS", 0), \
                mock.patch("radar.jobs.time.sleep"):
            return jobs.collect(["SDR"], ["Delhi"], 2, "tok")

    def test_success(self):
        self.assertEqual(len(self._run("SUCCEEDED", [apify_row(1), apify_row(2)])), 2)

    def test_failed_run_raises_with_partial_rows(self):
        with self.assertRaises(ApifyError) as cm:
            self._run("FAILED", [apify_row(1)])
        self.assertEqual(len(cm.exception.partial), 1)

    def test_zero_rows_raises(self):
        with self.assertRaises(ApifyError):
            self._run("SUCCEEDED", [])

    def test_missing_token_raises(self):
        with self.assertRaises(ApifyError):
            jobs.collect(["SDR"], ["Delhi"], 2, "")


class Scoring(unittest.TestCase):
    def test_intent_by_job_count_and_freshness(self):
        today = date(2026, 12, 10)
        mk = lambda n, posted: Company(name="A", jobs=[Job("SDR", "", "u", posted=posted) for _ in range(n)])
        self.assertEqual(scoring.intent_score(mk(1, "2026-01-01"), today), 15)
        self.assertEqual(scoring.intent_score(mk(1, "2026-12-09"), today), 20)
        self.assertEqual(scoring.intent_score(mk(5, "2026-12-09"), today), 40)

    def test_fit_is_rating_times_three_plus_size(self):
        self.assertEqual(scoring.fit_score(Company(name="A", gtm_fit=8, size=50), 10, 500), 34)
        self.assertEqual(scoring.fit_score(Company(name="A", gtm_fit=8, size=None), 10, 500), 29)
        self.assertEqual(scoring.fit_score(Company(name="A", gtm_fit=8, size=5000), 10, 500), 24)

    def test_reach_by_role(self):
        pts = RAW["reach_points"]
        person = lambda persona: Contact("N", "T", "u", persona)
        reach = lambda primary, backup=None: scoring.reach_score(Company(name="A", primary=primary, backup=backup), pts)
        self.assertEqual(reach(None), 0)
        self.assertEqual(reach(person("founder")), 20)
        self.assertEqual(reach(person("head_sales")), 18)
        self.assertEqual(reach(person("head_sales"), person("ceo")), 20)       # backup bonus, capped at 20
        self.assertEqual(reach(person("other")), 8)
        self.assertEqual(reach(person("revops"), person("ceo")), 16)


class PickingContacts(unittest.TestCase):
    def rows(self):
        return [
            {"_status": "found", "_rank": 1, "domain": "a.com", "fullName": "Hema HR", "jobTitle": "VP Human Resources",
             "linkedinUrl": "https://linkedin.com/in/hema"},
            {"_status": "found", "_rank": 2, "domain": "a.com", "fullName": "Raj Seth", "jobTitle": "Co-Founder & CEO",
             "linkedinUrl": "https://linkedin.com/in/raj?x=1"},
            {"_status": "found", "_rank": 3, "domain": "a.com", "fullName": "Tara Nair", "jobTitle": "Head of Sales",
             "linkedinUrl": "https://linkedin.com/in/tara"},
            {"_status": "found", "_rank": 4, "domain": "a.com", "fullName": "Dev CTO", "jobTitle": "CTO",
             "linkedinUrl": "https://linkedin.com/in/dev"},
        ]

    def test_small_company_prefers_founder_and_never_hr(self):
        people = contacts.pick_people(self.rows(), Company(name="A", size=20), settings())
        self.assertEqual([p.name for p in people], ["Raj Seth", "Tara Nair", "Dev CTO"])
        self.assertEqual(people[0].linkedin, "https://www.linkedin.com/in/raj")

    def test_bigger_company_prefers_head_of_sales(self):
        people = contacts.pick_people(self.rows(), Company(name="A", size=120), settings())
        self.assertEqual(people[0].name, "Tara Nair")

    def test_only_hr_found_means_blank(self):
        self.assertEqual(contacts.pick_people(self.rows()[:1], Company(name="A", size=20), settings()), [])

    def test_punctuation_in_titles_is_ignored(self):
        kw = {"head_sales": ["director sales", "head of sales"], "sales_manager": ["sales manager"]}
        for title in ("Director - Sales", "Director, Sales", "Head of Sales"):
            self.assertEqual(contacts.match_persona(title, ["head_sales"], kw), "head_sales")
        self.assertEqual(contacts.match_persona("Regional Sales Manager", ["head_sales"], kw), "sales_manager")
        self.assertEqual(contacts.match_persona("CTO", ["head_sales"], kw), "other")

    def test_unknown_size_uses_smallest_bracket(self):
        self.assertEqual(contacts.persona_order(None, RAW["persona_brackets"]), ["founder", "ceo", "head_sales"])

    def test_find_contacts_one_call_for_all_companies(self):
        a = Company(name="A", website="https://www.a.com/x", size=20)
        b = Company(name="B", website="https://b.com", size=20)
        rows = self.rows() + [{"_status": "miss", "domain": "b.com"}]
        with mock.patch.object(apify, "run_sync", return_value=rows) as call:
            contacts.find_contacts([a, b], settings())
        self.assertEqual(call.call_count, 1)
        self.assertEqual(sorted(call.call_args[0][1]["domains"]), ["a.com", "b.com"])
        self.assertEqual((a.primary.name, a.backup.name), ("Raj Seth", "Tara Nair"))
        self.assertIsNone(b.primary)

    def test_actor_failure_leaves_contacts_blank(self):
        a = Company(name="A", website="https://a.com", size=20)
        with mock.patch.object(apify, "run_sync", side_effect=ApifyError("boom")):
            contacts.find_contacts([a], settings())
        self.assertIsNone(a.primary)


def reply(status=200, content=None, text="", headers=None):
    r = mock.Mock(status_code=status, text=text or json.dumps(content), headers=headers or {})
    r.json.return_value = {"choices": [{"message": {"content": json.dumps(content)}}]}
    return r


VERDICT = {"skip": False, "skip_reason": "", "role_match": True, "category": "B2B SaaS", "gtm_fit": 9,
           "est_employees": 60, "what_they_do": "Sales software", "sells_to": "Businesses",
           "fit_reason": "Outbound-led B2B", "where_we_help": "Enrich accounts"}


class Qualify(unittest.TestCase):
    def company(self, **kw):
        return Company(name="LeadKart", jobs=[Job("SDR", "", "u")], about="Sells software.", **kw)

    def test_text_has_about_industry_and_job_post(self):
        c = self.company(industries="Software", description="Book demos.")
        text = qualify.build_text(c)
        self.assertIn("INDUSTRY: Software", text)
        self.assertIn("ABOUT THE COMPANY: Sells software.", text)
        self.assertIn("Book demos.", text)
        self.assertEqual(qualify.build_text(Company(name="X")), "")

    def test_prompt_uses_rules_from_config(self):
        prompt = qualify.build_prompt(self.company(), settings())
        for part in ("I build sales automations.", "B2B software companies.", "- Staffing firms",
                     "- Consumer brands", "Winning new business customers.", "LeadKart"):
            self.assertIn(part, prompt)

    def test_classify_returns_verdict_and_sends_strict_schema(self):
        with mock.patch.object(qualify.SESSION, "post", return_value=reply(content=VERDICT)) as post:
            self.assertEqual(qualify.classify(self.company(), settings())["gtm_fit"], 9)
        body = post.call_args.kwargs["json"]
        self.assertTrue(body["response_format"]["json_schema"]["strict"])
        self.assertEqual(post.call_args[0][0], "https://llm.test/v1/chat/completions")

    def test_rejected_key_and_no_credit_raise(self):
        for status, text in ((401, "bad key"), (429, '{"error":{"code":"insufficient_quota"}}')):
            with mock.patch.object(qualify.SESSION, "post", return_value=reply(status, text=text)):
                with self.assertRaises(qualify.LLMUnavailable):
                    qualify.classify(self.company(), settings())

    def test_missing_key_raises(self):
        s = settings()
        s.llm_key = ""
        with self.assertRaises(qualify.LLMUnavailable):
            qualify.classify(self.company(), s)

    def test_one_bad_answer_returns_empty(self):
        with mock.patch.object(qualify.SESSION, "post", return_value=reply(400, text="bad request")):
            self.assertEqual(qualify.classify(self.company(), settings()), {})
        broken = mock.Mock(status_code=200, text="x")
        broken.json.return_value = {"choices": [{"message": {"content": "not json"}}]}
        with mock.patch.object(qualify.SESSION, "post", return_value=broken):
            self.assertEqual(qualify.classify(self.company(), settings()), {})

    def test_rate_limit_waits_then_succeeds(self):
        limited = reply(429, text="slow down", headers={"retry-after": "1"})
        with mock.patch.object(qualify.SESSION, "post", side_effect=[limited, reply(content=VERDICT)]), \
                mock.patch("radar.qualify.time.sleep"):
            self.assertEqual(qualify.classify(self.company(), settings())["gtm_fit"], 9)

    def test_apply_verdict_is_type_safe(self):
        c = self.company()
        qualify.apply_verdict(c, {**VERDICT, "skip": "false", "gtm_fit": "7.6", "role_match": "yes"})
        self.assertIs(c.skip, False)                  # the TEXT "false" must not count as true
        self.assertEqual(c.gtm_fit, 8)
        self.assertIsNone(c.role_match)
        qualify.apply_verdict(c, {**VERDICT, "gtm_fit": 99})
        self.assertEqual((c.gtm_fit, c.size), (10, 60))


class RadarRun(unittest.TestCase):
    """The whole flow with every outside call faked."""

    def setUp(self):
        self.cli = load_script("radar")
        self.store = FakeStore()
        self.s = settings()
        self.people = [{"_status": "found", "_rank": 1, "domain": "leadkart.io", "fullName": "Raj Seth",
                        "jobTitle": "Founder", "linkedinUrl": "https://linkedin.com/in/raj"}]

    def run_main(self, rows, verdicts, apify_error=None, people=None):
        """verdicts: dict company name -> verdict dict, {} (AI failed) or an exception to raise."""
        def classify(c, s):
            v = verdicts.get(c.name, VERDICT)
            if isinstance(v, Exception):
                raise v
            return v

        def collect(*a, **k):
            if apify_error:
                raise ApifyError(apify_error, partial=jobs.to_jobs(rows, 2))
            return jobs.to_jobs(rows, 2)

        with mock.patch.object(self.cli, "open_store", lambda s: self.store), \
                mock.patch.object(self.cli.config, "load", lambda p: self.s), \
                mock.patch.object(self.cli.jobs, "collect", collect), \
                mock.patch.object(qualify, "classify", classify), \
                mock.patch.object(apify, "run_sync", return_value=self.people if people is None else people), \
                mock.patch("sys.argv", ["radar.py", "--days", "2"]):
            return self.cli.main()

    def test_good_company_saved_with_contact_and_score(self):
        code = self.run_main([apify_row(1), apify_row(2)], {})
        self.assertEqual(code, 0)
        row = self.store.leads[0]
        self.assertEqual((row["Key"], row["Primary name"], row["Reach"], row["GTM fit"]), ("leadkart", "Raj Seth", 20, 9))
        self.assertEqual(row["Score"], (22 + 5) + (27 + 10) + 20)   # 2 fresh jobs, fit 9, size ok, founder
        self.assertEqual(row["Primary LinkedIn"], "https://www.linkedin.com/in/raj")
        self.assertIn("Signal", row)

    def test_company_already_known_is_not_processed_again(self):
        self.store = FakeStore(known={"leadkart"})                    # e.g. a lead you deleted from the Sheet
        self.assertEqual(self.run_main([apify_row(1)], {}), 0)
        self.assertEqual((self.store.leads, self.store.skipped), ([], []))

    def test_skip_rules_and_reasons(self):
        rows = [apify_row(1, "Staffly"), apify_row(2, "Shopz"), apify_row(3, "Meh"), apify_row(4, "Support Co"),
                apify_row(5, "Randstad India"), apify_row(6, "Tiny", size=3), apify_row(7, "Accountants", title="Accountant")]
        verdicts = {"Staffly": {**VERDICT, "skip": True, "skip_reason": "staffing firm", "gtm_fit": 0},
                    "Shopz": {**VERDICT, "skip": True, "skip_reason": "sells to consumers", "gtm_fit": 1},
                    "Meh": {**VERDICT, "gtm_fit": 4, "fit_reason": "unclear"},
                    "Support Co": {**VERDICT, "role_match": False}}
        self.assertEqual(self.run_main(rows, verdicts), 0)
        why = {r["Company"]: r["Reason"] for r in self.store.skipped}
        self.assertEqual(why["Staffly"], "staffing firm")
        self.assertEqual(why["Shopz"], "sells to consumers")
        self.assertTrue(why["Meh"].startswith("low fit 4/10"))
        self.assertIn("job isn't the kind of role you track", why["Support Co"])
        self.assertTrue(why["Tiny"].startswith("size 3 outside"))
        self.assertNotIn("Randstad India", why)                       # excluded by name: never even seen
        self.assertNotIn("Accountants", why)                          # title filter: never even seen
        self.assertEqual(self.store.leads, [])

    def test_no_contact_still_saved_with_zero_reach(self):
        self.assertEqual(self.run_main([apify_row(1)], {}, people=[]), 0)
        self.assertEqual((self.store.leads[0]["Reach"], self.store.leads[0]["Primary name"]), (0, ""))

    def test_one_failed_ai_call_is_retried_next_run_not_saved(self):
        self.assertEqual(self.run_main([apify_row(1)], {"LeadKart": {}}), 0)
        self.assertEqual((self.store.leads, self.store.skipped), ([], []))
        self.assertEqual(self.store.keys(), set())                    # nothing remembered, so it comes back tomorrow

    def test_ai_out_of_credit_stops_with_error_and_remembers_nothing_unjudged(self):
        rows = [apify_row(1, "Good Co"), apify_row(2, "Next Co")]
        code = self.run_main(rows, {"Next Co": qualify.LLMUnavailable("out of credit")})
        self.assertEqual(code, 1)
        self.assertEqual([r["Company"] for r in self.store.leads], ["Good Co"])   # judged before the failure: kept
        self.assertNotIn("nextco", self.store.keys())

    def test_apify_failure_uses_partial_rows_then_exits_with_error(self):
        code = self.run_main([apify_row(1)], {}, apify_error="out of credit")
        self.assertEqual(code, 1)
        self.assertEqual(len(self.store.leads), 1)

    def test_company_without_any_text_is_skipped_with_reason(self):
        row = apify_row(1)
        for k in ("descriptionText", "companyDescription", "industries", "companyWebsite"):
            row.pop(k)
        self.assertEqual(self.run_main([row], {}), 0)
        self.assertTrue(self.store.skipped[0]["Reason"].startswith("no text to judge"))


class FakeWorksheet:
    """Just enough of a gspread worksheet: a grid of strings."""
    _next_id = 1

    def __init__(self, title, rows=1000, cols=5):
        self.title, self.grid = title, []
        self.row_count, self.col_count = rows, cols
        self.id = FakeWorksheet._next_id
        FakeWorksheet._next_id += 1

    def _cell(self, a1):
        letters = "".join(ch for ch in a1 if ch.isalpha())
        col = 0
        for ch in letters:
            col = col * 26 + ord(ch) - 64
        return int("".join(ch for ch in a1 if ch.isdigit())), col

    def update(self, values, a1, value_input_option=None):
        r0, c0 = self._cell(a1)
        for i, row in enumerate(values):
            while len(self.grid) < r0 + i:
                self.grid.append([])
            line = self.grid[r0 + i - 1]
            while len(line) < c0 - 1 + len(row):
                line.append("")
            for j, v in enumerate(row):
                line[c0 - 1 + j] = v

    def row_values(self, n):
        return list(self.grid[n - 1]) if len(self.grid) >= n else []

    def col_values(self, n):
        out = [r[n - 1] if len(r) >= n else "" for r in self.grid]
        while out and not out[-1]:
            out.pop()
        return out

    def add_rows(self, n):
        self.row_count += n

    def add_cols(self, n):
        self.col_count += n


class FakeBook:
    def __init__(self, *tabs):
        self.tabs = {t.title: t for t in tabs}

    def worksheet(self, title):
        if title not in self.tabs:
            import gspread
            raise gspread.WorksheetNotFound(title)
        return self.tabs[title]

    def add_worksheet(self, title, rows, cols):
        self.tabs[title] = FakeWorksheet(title, rows, cols)
        return self.tabs[title]

    def batch_update(self, body):
        return {}


class SheetMemory(unittest.TestCase):
    """The Sheet is the tool's memory. A lead you delete from it must never come back."""

    def open(self, book):
        from radar import store
        fake_gspread = mock.Mock()
        fake_gspread.WorksheetNotFound = __import__("gspread").WorksheetNotFound
        fake_gspread.service_account.return_value.open_by_key.return_value = book
        with mock.patch.dict("sys.modules", {"gspread": fake_gspread}):
            return store.SheetStore("id", "creds.json")

    def leads_tab(self):
        from radar import store
        ws = FakeWorksheet("Leads")
        ws.update([store.COLUMNS, ["oldco"] + [""] * (len(store.COLUMNS) - 1)], "A1")
        return ws

    def test_existing_leads_are_remembered_the_first_time(self):
        book = FakeBook(self.leads_tab())
        st = self.open(book)
        self.assertEqual(book.tabs["_known"].col_values(1), ["Key", "oldco"])
        self.assertIn("oldco", st.keys())

    def test_deleting_a_lead_row_does_not_bring_it_back(self):
        book = FakeBook(self.leads_tab())
        st = self.open(book)
        st.append([{"Key": "newco", "Company": "NewCo"}])
        self.assertEqual(book.tabs["Leads"].col_values(1)[-1], "newco")
        book.tabs["Leads"].grid.pop()                       # you delete the NewCo row by hand
        self.assertNotIn("newco", set(book.tabs["Leads"].col_values(1)))
        self.assertIn("newco", self.open(book).keys())      # a later run still knows it

    def test_skipped_and_leads_both_count(self):
        st = self.open(FakeBook(self.leads_tab()))
        st.skip([{"Key": "staffly", "Company": "Staffly", "Reason": "staffing"}])
        self.assertTrue({"oldco", "staffly"} <= st.keys())

    def test_rows_follow_your_column_order(self):
        from radar import store
        ws = self.leads_tab()
        head = list(store.COLUMNS)
        head[head.index("Company")], head[head.index("Score")] = head[head.index("Score")], head[head.index("Company")]
        ws.update([head], "A1")                              # you swapped two columns
        book = FakeBook(ws)
        self.open(book).append([{"Key": "k", "Company": "Acme", "Score": 77}])
        row = dict(zip(ws.grid[0], ws.grid[-1]))
        self.assertEqual((row["Company"], row["Score"]), ("Acme", 77))


if __name__ == "__main__":
    unittest.main()
