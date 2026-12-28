# /// script
# requires-python = ">=3.11"
# ///
"""Readiness index for NEON data products: how much a user has to know, times how much it is used.

    uv run neon.py > readiness.md          # the table, Markdown, to stdout
    uv run neon.py --product DP1.20120.001 # one product's change log, classified, one GET
    uv run neon.py --papers-from old.md    # the paper counts of an earlier table, not Zotero's
    uv run neon.py --self-check            # same run, then asserts on the result

For every product in NEON's data API this reads the change log its stewards have filed and sorts
each entry by what a user has to do about it: `flagged` (the fix is already in the product's
quality-flag columns: a clogged gauge, a drifting sensor), `redacted` (the bad values were
withdrawn), `changed` (the data or its meaning changed: a taxonomic synonym, a renamed sampling
point, a reduced design, a reprocessed release), `fault` (a sensor fault with no flag on it), `gap`
(sampling did not happen: a pandemic, a closed road), or `other`. It also counts the documents a
user is expected to read and the papers tagged with the product code in NEON's Zotero publications
library (group 2665225, whose tags carry item counts). The table is sorted by papers times the
entries that are neither flagged nor redacted, which is where many people rely on a product with
nothing in the data to warn them; the `changed` and `fault` entries themselves follow the table, as
the seed list for probes and the draft of a recipe. See README.md for what this stands in for and
what it misses.

NEON is the testbed, not the target: its API, change logs and tagged publication library make
the index computable in an afternoon. The method is meant for any repository that keeps the
equivalent records.

About 210 anonymous GETs, or 230 with Zotero's, at one a second, stdlib only, so `uv run` needs nothing installed.
"""
import datetime
import json
import re
import sys
import time
import urllib.error
import urllib.request

API = "https://data.neonscience.org/api/v0"
ZOTERO = "https://api.zotero.org/groups/2665225"  # NEON's publications library, tagged by product code
PRODUCT = re.compile(r"^DP\d\.\d{5}\.\d{3}$")

# ponytail: keyword rules, in priority order; a model over the entry text is the upgrade if these mislead
GAP = re.compile(r"covid|pandemic|quarantin|halt|not (be )?sampled|no sampling|closed|flood|fire|hurricane|"
                 r"suspend|cancel|operations ended", re.I)
FLAGGED = re.compile(r"flag|[a-z]QF\b", re.I)
# a resolution that mentions a flag only to say the rows do not carry one: never applied, or taken off again. Not
# "will be removed", "removed for all but X" or "unflagged in RELEASE-2021", where some or all of the rows still do
UNFLAGGED = re.compile(r"\b(not|no longer) flagged|\bno flagging|flag(s|ging)? (was |were )?removed(?! for (?!this))", re.I)
STILL_FLAGGED = re.compile(r"remains? flagged", re.I)
# the data withdrawn, not any "removed from" or "redacted": NEON also removes obfuscation routines and sensors
REDACTED = re.compile(r"\bdata (\w+ ){0,2}redacted|\bredacted (\w+ ){0,4}data|(?<!not )set to (null|na)\b|"
                      r"permanently removed from", re.I)
CHANGED = re.compile(r"taxonom|synonym|effort|renam|named|called|format|field|reprocess|republish|design|method|"
                     r"protocol|unit|duplicat|obfuscat|interval|reduc|increas|discontinu|convert|identif|relocat|"
                     r"algorithm|atbd|equation|table|column|swap", re.I)
FAULT = re.compile(r"sensor|sonde|probe|drift|clog|calibrat|power|battery|buried|foul|wiper|transducer|gauge|"
                   r"malfunction|logger|cable|firmware", re.I)


def kind(entry):
    """What a user has to do about a change-log entry, from its text.

    flagged: the fix is in the quality-flag columns; redacted: the bad values were withdrawn; gap: sampling did
    not happen; changed: the data or its meaning changed and only the entry says so; fault: a sensor fault with
    no flag on it, an unflagged bad span; other.

    The resolution is read before the issue, because what the stewards did decides what is left for a user to
    do: data flagged because of a flood are flagged, not a gap.
    """
    issue, resolution = entry.get("issue") or "", entry.get("resolution") or ""
    text = issue + " " + resolution
    if FLAGGED.search(resolution) and (STILL_FLAGGED.search(resolution) or not UNFLAGGED.search(resolution)):
        return "flagged"
    if REDACTED.search(resolution):
        return "redacted"
    if GAP.search(issue):
        return "gap"
    if CHANGED.search(text):
        return "changed"
    if FAULT.search(text):
        return "fault"
    return "other"


def distinct(logs):
    """The change-log entries with a repeated filing counted once: the same text, span and sites.

    Compares the entries rather than skipping those with a `parentIssueID`, because a parent is not the
    original of a copy: NEON files one fault at many sites as an entry each, all naming the first as
    parent, and each is a span of its own.
    """
    first = {}
    for c in logs:
        first.setdefault(tuple(" ".join((c.get(k) or "").split()) for k in (
            "issue", "resolution", "dateRangeStart", "dateRangeEnd", "locationAffected")), c)
    return list(first.values())


def sites_named(logs, domains):
    """The sites a change log names, from its free text, or "all"; `domains` maps each site code to its domain.

    Only codes in NEON's site list count, since `locationAffected` also holds measurement levels, plots and prose
    ("D17 SOAP measurement level 6 (000.060)" is one site). A domain with no site named means all of its sites.
    """
    named = set()
    for c in logs:
        where = c.get("locationAffected") or ""
        here = set(re.findall(r"\b[A-Z]{4}\b", where)) & domains.keys()
        if not here and re.match(r"\s*all\b", where, re.I):
            return "all"
        within = set(re.findall(r"\bD\d\d\b", where))
        named |= here or {s for s, d in domains.items() if d in within}
    return str(len(named))


def get(url):
    """One GET, one second apart, honouring Retry-After once."""
    for attempt in (1, 2):
        try:
            with urllib.request.urlopen(urllib.request.Request(url), timeout=60) as r:
                body = json.load(r)
                time.sleep(1)
                return body
        except urllib.error.HTTPError as e:
            if attempt == 2 or e.code not in (429, 503):
                raise
            time.sleep(int(e.headers.get("Retry-After", "10")))


def papers_per_product():
    """Zotero's /tags carries numItems per tag, so no per-product query is needed."""
    papers, malformed, start = {}, [], 0
    while True:
        page = get(f"{ZOTERO}/tags?limit=100&start={start}")
        for t in page:
            tag = t["tag"]
            if tag.startswith("DP"):
                if PRODUCT.match(tag):
                    papers[tag] = t["meta"]["numItems"]
                else:
                    malformed.append(tag)
        if len(page) < 100:
            return papers, malformed
        start += 100


def papers_from(table):
    """The paper counts in an earlier table, and the day they were made, which outlives being carried over twice."""
    lines = table.splitlines()
    day = re.search(r"papers counted (\d{4}-\d\d-\d\d)", table) or re.search(r"generated (\d{4}-\d\d-\d\d)", table)
    cells = [[c.strip() for c in line.strip("|").split("|")] for line in lines if line.startswith("| ")]
    if not cells or not day or "Papers" not in cells[0]:
        return {}, ""
    at = cells[0].index("Papers")
    return {c[0]: int(c[at]) for c in cells[1:] if PRODUCT.match(c[0]) and int(c[at])}, day[1]


def product_rows(papers):
    rows = []
    domains = {s["siteCode"]: s["domainCode"] for s in get(f"{API}/sites")["data"]}
    for p in get(f"{API}/products")["data"]:  # NEON wraps its body in data; Zotero does not
        code = p["productCode"]
        d = get(f"{API}/products/{code}")["data"]
        logs = distinct(d.get("changeLogs") or [])
        kinds = [kind(c) for c in logs]
        rows.append({
            "code": code, "name": p["productName"], "status": p["productStatus"],
            "papers": papers.get(code, 0),
            "logs": len(logs),
            "changed": kinds.count("changed"), "fault": kinds.count("fault"), "flagged": kinds.count("flagged"),
            "redacted": kinds.count("redacted"), "gap": kinds.count("gap"), "other": kinds.count("other"),
            # the entries nothing in the data handles; redacted ones left no bad value behind to misread
            "unhandled": len(logs) - kinds.count("flagged") - kinds.count("redacted"),
            "entries": [(k, c) for c, k in zip(logs, kinds) if k in ("changed", "fault")],
            "unresolved": sum(1 for c in logs if not c.get("resolvedDate")),
            "sites": sites_named(logs, domains),
            # many logs start on 2010-01-01 or 2012-01-01, before the site existed: a default, not a date
            "since": min((c["dateRangeStart"][:10] for c in logs if c.get("dateRangeStart")), default=""),
            "docs": len(d.get("specs") or []),
        })
    # ponytail: papers x unhandled entries is a naive score; weight by kind or by span if it misleads
    rows.sort(key=lambda r: (-(r["papers"] * r["unhandled"]), -r["unhandled"], -r["papers"], r["code"]))
    return rows


def render(rows, papers, malformed, counted=""):
    """The table, as Markdown; `counted` is the day the paper counts were made, if they are from an earlier table."""
    source = (f"papers counted {counted} and carried over from an earlier table, so a product added since has 0"
              if counted else f"{len(malformed)} malformed product tags ignored: {', '.join(sorted(malformed))}")
    out = [f"# NEON readiness index, generated {datetime.date.today()} by neon.py from "
           "https://github.com/gaurav/agent-readiness", "",
           f"{len(rows)} products; {sum(1 for r in rows if r['papers'])} have at least one paper tagged with their "
           f"code in NEON's Zotero library ({sum(papers.values())} product tags over {len(papers)} codes; "
           f"{source}); "
           f"{sum(1 for r in rows if r['logs'])} have change-log entries.", "",
           "Sorted by papers × entries neither flagged nor redacted. Each change-log entry is sorted by what a user "
           "has to do about it: *flagged*, the fix is in the quality-flag columns; *redacted*, the bad values were "
           "withdrawn; *changed*, the data or its meaning changed and only the entry says so; *fault*, a sensor "
           "fault with no flag on it, so an unflagged bad span; *gap*, sampling did not happen; *other*. *Sites* is "
           "how many of NEON's sites the log names, or *all* when an entry says all sites or all of one type; *since* is the earliest date it affects (often a placeholder); *docs* is the "
           "product's user guide, protocol and quick-start files.", "",
           "| Code | Name | Status | Papers | Changed | Fault | Gap | Other | Flagged | Redacted | Unresolved | Sites | Since | Docs |",
           "|---|---|---|---|---|---|---|---|---|---|---|---|---|---|"]
    for r in rows:
        out.append(f"| {r['code']} | {r['name']} | {r['status']} | {r['papers']} | {r['changed']} | {r['fault']} | "
                   f"{r['gap']} | {r['other']} | {r['flagged']} | {r['redacted']} | {r['unresolved']} | {r['sites']} | {r['since']} | "
                   f"{r['docs']} |")
    out += ["", "## Entries that changed the data or its meaning, or left an unflagged fault", "",
            "For products with at least one tagged paper, every *changed* and *fault* entry: the span and sites it "
            "affects, what was wrong, and what was done. Each is a question an agent should answer differently on "
            "either side of the span, and the *changed* ones together are the draft of the product's recipe.", ""]
    for r in rows:
        if not r["papers"] or not r["entries"]:
            continue
        out += [f"### {r['code']} {r['name']} ({r['papers']} papers, {r['changed']} changed, {r['fault']} fault)", ""]
        out += [entry_line(k, c) for k, c in r["entries"]] + [""]
    return "\n".join(out)


def entry_line(k, c):
    span = f"{(c.get('dateRangeStart') or '')[:10]} to {(c.get('dateRangeEnd') or '')[:10]}"
    where = c.get("locationAffected") or ""
    issue = " ".join((c.get("issue") or "").split())
    fix = " ".join((c.get("resolution") or "").split())
    return f"- *{k}*, **{span}**, {where}: {issue} **Resolution:** {fix}"


def product_changelog(code):
    """One product's change log, every entry with its kind, as Markdown: one GET, no Zotero."""
    d = get(f"{API}/products/{code}")["data"]
    filed = d.get("changeLogs") or []
    logs = distinct(filed)
    repeats = f" (filed as {len(filed)}; a repeated filing counts once)" if len(filed) > len(logs) else ""
    out = [f"# {code} {d['productName']}: change log, {len(logs)} entries{repeats}, read {datetime.date.today()} by "
           f"neon.py from https://github.com/gaurav/agent-readiness", "",
           f"Source: https://data.neonscience.org/api/v0/products/{code} (`changeLogs`); the same entries are the "
           f"issue log on https://data.neonscience.org/data-products/{code}. Each is prefixed with the kind the "
           "classifier assigns: flagged, redacted, changed, fault, gap or other. Entries are in the API's order.", ""]
    out += [entry_line(kind(c), c) for c in logs]
    return "\n".join(out) + "\n"


if __name__ == "__main__":
    if "--product" in sys.argv:
        sys.stdout.write(product_changelog(sys.argv[sys.argv.index("--product") + 1]))
        sys.exit()
    malformed, carried = [], ""
    if "--papers-from" in sys.argv:
        path = sys.argv[sys.argv.index("--papers-from") + 1]
        with open(path, encoding="utf-8") as f:
            papers, carried = papers_from(f.read())
        if not papers:
            sys.exit(f"neon.py: no paper counts in {path}. Redirecting the output to the same file empties it "
                     "before it is read: write to another file, then move it.")
    else:
        papers, malformed = papers_per_product()
        if not papers:  # the library was emptied in December 2026; zeros would rank nothing and look like a result
            sys.exit(f"neon.py: no product tags in NEON's Zotero library ({ZOTERO}), so there is nothing to rank by. "
                     "Pass --papers-from an earlier table to use its counts.")
    counted = carried or str(datetime.date.today())
    rows = product_rows(papers)
    text = render(rows, papers, malformed, carried)
    if "--self-check" in sys.argv:
        by_code = {r["code"]: r for r in rows}
        assert len(rows) > 150, len(rows)
        assert by_code["DP1.20120.001"]["logs"] > 0, "macroinvertebrates should carry change-log entries"
        assert by_code["DP1.20120.001"]["papers"] > 0, "macroinvertebrates should have tagged papers"
        assert by_code["DP1.20120.001"]["changed"] > 0, "the synonymy and effort entries should classify as changed"
        assert by_code["DP1.00006.001"]["flagged"] > by_code["DP1.00006.001"]["changed"], "precipitation is mostly flagged"
        assert kind({"issue": "Sensor clogged", "resolution": "Applied manual flagging."}) == "flagged"
        assert kind({"issue": "Taxonomic synonomy", "resolution": "began using the scientificName X"}) == "changed"
        assert kind({"issue": "Safety measures during the COVID-19 pandemic", "resolution": "Sampling reduced."}) == "gap"
        for resolution, expected in (  # NEON's own wordings
                ("Data flagged between time sensor was covered and when it was powered down.", "flagged"),
                ("Affected data were given a SciRvwQF, but were not set to NA.", "flagged"),
                ("Manual flagging applied. Data prior to 2020-07 will remain unflagged in RELEASE-2021.", "flagged"),
                ("Reprocessed and their manual flags removed. RMNP remains flagged.", "flagged"),
                ("Manual flag removed for SCBI - issue resolved by reprocessing.", "flagged"),
                ("In the future the flags will be removed.", "flagged"),
                ("Manual flagging applied. Manual flag removed - issue resolved by reprocessing.", "changed"),
                ("Data collected after the beginning of water year 2022 were no longer flagged.", "fault"),
                ("The data were NOT flagged because the impact was small.", "fault"),
                ("Data redacted and power restored", "redacted"),
                ("Redacted false 0s from published data.", "redacted"),
                ("The state-level obfuscation routine was removed from the data publication process. Sensitive species "
                 "remain redacted at National Parks.", "changed"),
                ("Sensor offline until reinstallation", "fault")):
            assert kind({"issue": "Sensor", "resolution": resolution}) == expected, (resolution, expected)
        assert kind({"issue": "Sensor shut down due to COVID-19", "resolution": "Data flagged."}) == "flagged"
        domains = {"SOAP": "D17", "TEAK": "D17", "POSE": "D02"}
        for where, expected in ((["D17 SOAP measurement level 6 (000.060)", "SOAP, level 1, level 2"], "1"),
                                (["D17", "POSE"], "3"), (["POSE", "All terrestrial sites."], "all"),
                                (["All SOAP soil plots (HOR: 001, 002)"], "1"), (["Under investigation"], "0")):
            assert sites_named([{"locationAffected": w} for w in where], domains) == expected, where
        assert all(r["sites"] == "all" or int(r["sites"]) <= 81 for r in rows), "NEON has 81 sites"
        assert kind({"issue": "Dissolved Oxygen sensor is drifting.", "resolution": "Sensor was cleaned."}) == "fault"
        filed = {"id": "1", "issue": "Windows moved", "resolution": "Updated", "locationAffected": "All",
                 "dateRangeStart": "2014-07-01T00:00:00Z", "dateRangeEnd": "2026-01-01T00:00:00Z"}
        again = filed | {"id": "2", "parentIssueID": "1", "issue": "Windows  moved"}
        elsewhere = again | {"id": "3", "locationAffected": "POSE"}
        assert distinct([filed, again, elsewhere]) == [filed, elsewhere], "a repeated filing counts once, another site's does not"
        counts = {r["code"]: r["papers"] for r in rows if r["papers"]}
        assert papers_from(text) == (counts, counted), "--papers-from reads back this table's counts and the day they were made"
        first = "# NEON readiness index, generated 2026-10-13 by neon.py\n\n| Code | Name | Papers |\n|---|---|---|\n"
        assert papers_from(first + "| DP1.00006.001 | Rain | 22 |\n| DP1.00007.001 | Snow | 0 |\n") == (
            {"DP1.00006.001": 22}, "2026-10-13"), "a table that counted its own papers is dated by its heading"
        assert papers_from("") == ({}, ""), "an emptied table has no counts, which main refuses"
        one = product_changelog("DP1.20120.001")
        assert one.count("\n- *") == by_code["DP1.20120.001"]["logs"], "--product lists one line per entry"
        print(f"self-check ok: {len(rows)} products, top {rows[0]['code']} {rows[0]['name']}", file=sys.stderr)
    else:
        sys.stdout.write(text)
