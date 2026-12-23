"""Decides what a scheduled run does, so the site stays current although GitHub starts only some scheduled runs.

GitHub drops many scheduled runs when it is busy, so the workflow asks for one every half hour and this script says
what is due, from the times saved by earlier runs:
  normal  the last write-up by the AI model is 5.5 hours old or more (at most five a day, within the free allowance)
  fresh   the news is 90 minutes old or more: new stories, posts and ranking, without the AI model
  skip    the site is current; the run ends here

Prints mode=<answer> for the workflow. The answer only depends on the clock and data/state.json, docs/feed.json.
"""
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
WRITE_UP_H, FRESH_H = 5.5, 1.5


def age_h(stamp, now):
    try:
        t = datetime.fromisoformat(str(stamp))
        t = t if t.tzinfo else t.replace(tzinfo=timezone.utc)
        return max(0.0, (now - t) / timedelta(hours=1))
    except ValueError:
        return 999.0


def load(path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def decide(state, feed, now):
    # a write-up that broke off is tried again after two hours, not every half hour
    if age_h(state.get("written_up"), now) >= WRITE_UP_H and age_h(state.get("write_up_tried"), now) >= 2:
        return "normal"
    return "fresh" if age_h(feed.get("generated"), now) >= FRESH_H else "skip"


if __name__ == "__main__":
    print("mode=" + decide(load(ROOT / "data" / "state.json"), load(ROOT / "docs" / "feed.json"),
                           datetime.now(timezone.utc)))
