"""
Vocabulary SRS scheduler for the real, already-existing "Vocabulary SRS"
Notion database (workspace: 77a's Notion).

IMPORTANT: this database's schema is NOT the generic one described in an
earlier SETUP.md draft (which used "Grade 1..5" / "Mastered" / "Current
Total (hrs)"). The live database actually uses "Score 1..5" / a "Status"
status property with a "Library" staging step / "Interval Hours" / "Added
At". This script targets the REAL schema, confirmed directly against the
live database on 2026-12-13.

What it does, every time it runs:
  1. Finds words sitting in the Library that the person has ticked
     "Start Memorizing" on, and starts their review clock: sets "Added At"
     to now, schedules the first review 1 hour out, and moves Status to
     "Scheduled".
  2. Finds Scheduled words that were just graded (exactly one of the five
     "Score N" checkboxes ticked), computes the next review date using the
     agreed formula, applies the 1-year mastery cap (Status -> "Mastered"),
     then un-ticks the score boxes so the row is ready for its next review.
  3. Leaves Library words with "Start Memorizing" still unticked, and
     already-Mastered words, untouched.

Required Notion database properties (exact names, case-sensitive):
  - Word               (Title)
  - Language            (Select)
  - Unit                (Select)              <- not touched by this script
  - Word Code           (Text)                <- not touched by this script
  - Status              (Status: New, Library, Scheduled, Mastered)
  - Start Memorizing    (Checkbox)
  - Added At            (Date, with time)     <- anchor for the formula, set once
  - Interval Hours      (Number)              <- internal state, don't edit by hand
  - Review Count        (Number)
  - Next Review         (Date, with time)
  - Score 1 .. Score 5  (Checkbox, five separate properties)

Environment variables required:
  NOTION_TOKEN         - the integration's internal token
  NOTION_DATABASE_ID   - the database's ID (from its URL)
"""

import os
from datetime import datetime, timedelta, timezone

from notion_client import Client

# ---- the agreed formula ---------------------------------------------------
MASTERY_HOURS = 365 * 24          # a word graduates once its interval passes 1 year
GRADE_MULTIPLIERS = {3: 2.29, 4: 2.52, 5: 2.75}
STEP_BACK_DIVISOR = 2.29
MIN_TOTAL_HOURS = 1.0


def apply_grade(old_total_hours: float, grade: int):
    """Returns (new_total_hours, gap_hours, mastered)."""
    if grade == 1:
        new_total = MIN_TOTAL_HOURS
    elif grade == 2:
        new_total = max(old_total_hours / STEP_BACK_DIVISOR, MIN_TOTAL_HOURS)
    elif grade in GRADE_MULTIPLIERS:
        new_total = old_total_hours * GRADE_MULTIPLIERS[grade]
    else:
        raise ValueError(f"invalid grade {grade}")

    # Strict ">" (not ">="): grade 1/2 at the floor (old_total already at
    # MIN_TOTAL_HOURS, e.g. the very first review ever) produce
    # new_total == old_total. That must still take the "direct" branch
    # below, or the word would be rescheduled with a 0-hour gap (due
    # again immediately) instead of after MIN_TOTAL_HOURS.
    if new_total > old_total_hours:
        gap_hours = new_total - old_total_hours
    else:
        # a reset/step-back (or a floor-to-floor grade 1/2 at the very
        # first review) can't be expressed as "time elapsing backward";
        # use the smaller (or equal) total directly as the forward gap
        # from now.
        gap_hours = new_total

    mastered = new_total >= MASTERY_HOURS
    return new_total, gap_hours, mastered


# ---- Notion plumbing --------------------------------------------------------

def get_client():
    token = os.environ["NOTION_TOKEN"]
    return Client(auth=token)


def get_all_pages(notion, database_id):
    pages = []
    cursor = None
    while True:
        resp = notion.databases.query(
            database_id=database_id,
            start_cursor=cursor,
            page_size=100,
        )
        pages.extend(resp["results"])
        if not resp.get("has_more"):
            break
        cursor = resp.get("next_cursor")
    return pages


def get_checked_score(props):
    for g in (1, 2, 3, 4, 5):
        prop = props.get(f"Score {g}")
        if prop and prop.get("checkbox"):
            return g
    return None


def get_number(props, name, default=0.0):
    prop = props.get(name)
    if not prop:
        return default
    val = prop.get("number")
    return val if val is not None else default


def get_status(props):
    prop = props.get("Status", {})
    status = prop.get("status")
    return status.get("name") if status else None


def process_page(notion, page):
    props = page["properties"]
    page_id = page["id"]
    status = get_status(props)

    # already mastered -> never touch again
    if status == "Mastered":
        return "already_mastered"

    # Case 1: still in the Library, waiting to be started.
    if status == "Library":
        start_prop = props.get("Start Memorizing", {})
        if not start_prop.get("checkbox"):
            return "waiting_in_library"

        now = datetime.now(timezone.utc)
        next_due = now + timedelta(hours=MIN_TOTAL_HOURS)
        notion.pages.update(
            page_id=page_id,
            properties={
                "Added At": {"date": {"start": now.isoformat()}},
                "Interval Hours": {"number": MIN_TOTAL_HOURS},
                "Review Count": {"number": 0},
                "Next Review": {"date": {"start": next_due.isoformat()}},
                "Status": {"status": {"name": "Scheduled"}},
            },
        )
        return "started"

    # Case 2: Scheduled and just graded.
    if status == "Scheduled":
        grade = get_checked_score(props)
        if grade is None:
            return "skipped"  # not due / not graded yet

        old_total = get_number(props, "Interval Hours", default=MIN_TOTAL_HOURS)
        review_count = int(get_number(props, "Review Count", default=0))
        now = datetime.now(timezone.utc)

        new_total, gap_hours, mastered = apply_grade(old_total, grade)

        update_props = {
            "Interval Hours": {"number": new_total},
            "Review Count": {"number": review_count + 1},
            "Score 1": {"checkbox": False},
            "Score 2": {"checkbox": False},
            "Score 3": {"checkbox": False},
            "Score 4": {"checkbox": False},
            "Score 5": {"checkbox": False},
        }
        if mastered:
            update_props["Status"] = {"status": {"name": "Mastered"}}
            update_props["Next Review"] = {"date": None}
        else:
            next_due = now + timedelta(hours=gap_hours)
            update_props["Next Review"] = {"date": {"start": next_due.isoformat()}}

        notion.pages.update(page_id=page_id, properties=update_props)
        return "graded"

    # Status is "New" or anything else unrecognized -> leave untouched.
    return "skipped_unknown_status"


def main():
    notion = get_client()
    database_id = os.environ["NOTION_DATABASE_ID"]

    pages = get_all_pages(notion, database_id)
    counts = {}

    for page in pages:
        try:
            result = process_page(notion, page)
            counts[result] = counts.get(result, 0) + 1
        except Exception as exc:  # keep going even if one row has a problem
            print(f"error processing page {page.get('id')}: {exc}")

    print(f"done: {counts}")


if __name__ == "__main__":
    main()
