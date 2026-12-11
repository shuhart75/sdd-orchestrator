"""Print the saved journal of an ordinary assignment after its last resume."""

import argparse
from datetime import datetime
import json
from pathlib import Path
import re
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from bootstrap import app_root


def load(path):
    return json.loads(path.read_text(encoding="utf-8"))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("assignment_id", help="Идентификатор сохранённого поручения")
    args = parser.parse_args()
    if not re.fullmatch(r"[a-f0-9]{32}", args.assignment_id):
        parser.error("Ожидается идентификатор поручения из 32 шестнадцатеричных символов.")

    run = app_root() / "operator-control" / args.assignment_id
    try:
        plan = load(run / "general-plan.json")
        state = load(run / "state.json")
        resumed_at = max((load(path)["at"] for path in run.glob("resume-*.json")), default=None)
    except (OSError, ValueError, KeyError) as exc:
        parser.exit(1, f"Не удалось прочитать журнал поручения: {exc}\n")

    print("Статус поручения:", state["status"])
    if resumed_at is None:
        print("В журнале этого поручения пока нет возобновления.")
        return

    print("Последнее возобновление:", datetime.fromtimestamp(resumed_at).isoformat())
    journal = plan.get("step_journal", {})
    for step in plan["steps"]:
        key = step["id"]
        transitions = [item["status"] for item in journal.get(key, []) if item["at"] >= resumed_at]
        attempts = [
            (item["phase"], item.get("session"))
            for item in step.get("attempts", [])
            if item["at"] >= resumed_at
        ]
        print(key, step["status"], "переходы:", transitions, "сессии:", attempts)
        for item in step.get("recovery_history", []):
            if item["at"] >= resumed_at:
                print("  ", item.get("phase"), item.get("detail"))


if __name__ == "__main__":
    main()
