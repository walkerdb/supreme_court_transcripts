#!/usr/bin/env python3
"""
Script to find new/missing cases, and cases that have changed since we
saved them (e.g. were decided or reargued), and update the repo with that

Usage: update.py [term ...]
With no arguments, checks the most recent terms.
"""

import json
import sys
from datetime import date
from pathlib import Path
import traceback

import requests
from ratelimit import limits, sleep_and_retry
from requests.adapters import HTTPAdapter
from urllib3.util import Retry

YEARS_TO_GO_BACK = 2
TIMEOUT_SECONDS = 60
CASES_DIR = Path("oyez/cases")
SUMMARIES_PATH = Path("oyez/case_summaries.json")

session = requests.Session()
session.mount(
    "https://",
    HTTPAdapter(
        max_retries=Retry(
            total=4, backoff_factor=2, status_forcelist=[429, 500, 502, 503, 504]
        )
    ),
)


@sleep_and_retry
@limits(calls=10, period=10)  # no more than 1 call per second
def get_http_json(url):
    print(f"Getting {url}")
    response = session.get(url, timeout=TIMEOUT_SECONDS)
    response.raise_for_status()
    return response.json()


def case_key(summary):
    """
    Identifies a case. Oyez docket numbers sometimes have stray whitespace,
    which can come and go between fetches.
    """
    return (summary["term"], (summary["docket_number"] or "").strip())


def case_path(term, docket):
    return CASES_DIR / f"{term}.{docket.replace(' ', '_')}.json"


def transcript_path(term, docket, number):
    path = case_path(term, docket)
    return path.with_name(f"{path.stem}-t{number:02d}.json")


def read_json(path):
    return json.loads(path.read_text()) if path.exists() else None


def write_json(path, data):
    """Write data, unless only the view counter changed. Returns whether it wrote"""
    old = read_json(path)
    if isinstance(old, dict) and isinstance(data, dict):
        if {**old, "view_count": 0} == {**data, "view_count": 0}:
            return False
    path.write_text(json.dumps(data, indent=2))
    return True


def get_case(url):
    """Get the info of the case and fetch all
    transcripts that the info links to"""
    docket_data = get_http_json(url)
    if not isinstance(docket_data, dict):
        # for unknown cases, oyez responds with a list of other cases
        raise ValueError(f"{url} did not return a case")

    if not (
        "oral_argument_audio" in docket_data and docket_data["oral_argument_audio"]
    ):
        # no oral arguments for this case yet
        # fail so we will try again later
        print(f"No oral arguments for {url}")
        return (docket_data, [])

    oral_argument_audio = docket_data["oral_argument_audio"]
    transcripts = []
    for link in oral_argument_audio:
        t = get_http_json(link["href"])
        transcripts.append(t)

    return docket_data, transcripts


def write_case(term, docket, docket_data, transcripts):
    """
    Writes term.docket.json file with docket_data
    For each transcript, writes the term.docket-t##.json file
    Returns whether anything changed
    """
    changed = write_json(case_path(term, docket), docket_data)
    for number, transcript in enumerate(transcripts, start=1):
        changed |= write_json(transcript_path(term, docket, number), transcript)
    return changed


def fetch_cases(cases):
    """
    cases is a map of tuples to Summary (term, docket) : {SUMMARY}
    For each case, fetch the docket and transcript data and write to a file

    return the list of cases that were saved, and the list that failed
    """
    saved = []
    failed = []
    for count, ((term, docket), summary) in enumerate(cases.items(), start=1):
        print(f"Trying: {term}/{docket}\t\t{count}/{len(cases)}")
        try:
            docket_data, transcripts = get_case(summary["href"])
            if not transcripts:
                # No transcripts for this case yet
                continue

            if write_case(term, docket, docket_data, transcripts):
                saved.append((term, docket))
        except Exception:
            traceback.print_exc()
            print(f"Failed for {term}/{docket}, continuing anyways")
            failed.append((term, docket))
    return saved, failed


def is_outdated(key, known_summary, summary):
    """Whether a case we already have should be fetched again"""
    if summary.get("timeline") != known_summary.get("timeline"):
        return True

    # Oyez can mark a case as decided before it adds the decision itself
    events = [event["event"] for event in summary.get("timeline") or [] if event]
    if "Decided" in events:
        case = read_json(case_path(*key))
        if case is None or not case.get("decisions"):
            return True

    # Audio can likewise be published before its transcript
    first_transcript = read_json(transcript_path(*key, 1))
    return first_transcript is None or not first_transcript.get("transcript")


def find_cases_to_fetch(known_map, years):
    """
    Fetch all summaries for given years and find any that are
    missing from, or newer than, the local "known_map"
    """
    to_fetch = {}
    for year in years:
        summary_url = f"https://api.oyez.org/cases?per_page=0&filter=term:{year}"
        for summary in get_http_json(summary_url):
            key = case_key(summary)
            if key not in known_map or is_outdated(key, known_map[key], summary):
                to_fetch[key] = summary

    return to_fetch


def years_to_recheck():
    """
    Makes a list of years going back to
    YEARS_TO_GO_BACK
    e.g. [2018, 2019]
    """
    cur_year = date.today().year
    return list(range(cur_year - YEARS_TO_GO_BACK + 1, cur_year + 1))


def main():
    """
    Find any cases that are new or updated on the server
    and fetch the case info and transcripts for them.
    For all cases this is succesful for, also update case_summaries
    """
    years = sys.argv[1:] or years_to_recheck()
    summaries = json.loads(SUMMARIES_PATH.read_text())
    known_map = {case_key(summary): summary for summary in summaries}
    to_fetch = find_cases_to_fetch(known_map, years)

    print(f"{len(to_fetch)} new or outdated cases")
    print(list(to_fetch))

    saved, failed = fetch_cases(to_fetch)

    for key in saved:
        if key in known_map:
            # update in place, to keep the file's order stable
            known_map[key].clear()
            known_map[key].update(to_fetch[key])
        else:
            summaries.append(to_fetch[key])

    print(f"Updated {len(saved)} records, {len(failed)} failed")
    if saved:
        SUMMARIES_PATH.write_text(json.dumps(summaries, indent=2))

    if failed and len(failed) == len(to_fetch):
        sys.exit("Every case failed to fetch")


if __name__ == "__main__":
    main()
