import json
from datetime import datetime, timedelta
from pathlib import Path
from threading import Lock
from uuid import uuid4

from flask import Flask, abort, redirect, render_template, request, url_for

app = Flask(__name__)
ROOT = Path(__file__).parent
STATE = ROOT / "state.json"
LOCK = Lock()
HOUR = timedelta(hours=1)


def load():
    if STATE.exists():
        return json.loads(STATE.read_text(encoding="utf-8"))

    data = json.loads((ROOT / "data.json").read_text(encoding="utf-8"))
    return dict(
        data,
        step="connect",
        selected=data["calendars"],
        blocks=[],
        question=None,
        learned={},
        checked={},
    )


def save(data):
    temporary = STATE.with_suffix(".tmp")
    temporary.write_text(
        json.dumps(data, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    temporary.replace(STATE)


def timestamp(value):
    result = datetime.fromisoformat(value)
    if result.tzinfo is not None:
        raise ValueError("Enter a local date and time.")
    return result


def iso(value):
    return value.isoformat(timespec="minutes")


def collides(start, end, rows):
    return any(
        iso(start) < row["end"] and iso(end) > row["start"]
        for row in rows
    )


def busy(data):
    return [
        event for event in data["events"]
        if event["calendar"] in data["selected"]
    ]


def find_slot(data, task, blocks, earliest, preferred=True):
    rhythm = data["rhythm"]
    duration = timedelta(minutes=task["minutes"])
    occupied = busy(data) + blocks

    if preferred and task["date"]:
        earliest = max(earliest, timestamp(task["date"]))

    for offset in range(7):
        day = earliest.date() + timedelta(days=offset)
        start = max(earliest, timestamp(f"{day}T{rhythm['start']}"))
        end = timestamp(f"{day}T{rhythm['end']}")

        while start + duration <= end:
            if not collides(start, start + duration, occupied):
                return {
                    "id": task["id"],
                    "title": task["title"],
                    "start": iso(start),
                    "end": iso(start + duration),
                    "done": False,
                    "pinned": False,
                    "note": "Available time during your working hours.",
                }
            start += timedelta(minutes=5)

    return None


def schedule(data, task, preferred=True):
    now = timestamp(data["now"])
    block = find_slot(data, task, data["blocks"], now, preferred)

    if preferred and task["due"] and (not block or block["end"][:10] > task["due"]):
        earlier = find_slot(data, task, data["blocks"], now, preferred=False)
        if earlier and (not block or earlier["end"] < block["end"]):
            block = earlier

    if block:
        data["blocks"].append(block)


def task_for(data, task_id):
    return next((task for task in data["tasks"] if task["id"] == task_id), None)


def repair(data, event):
    limit = timestamp(data["now"]) + HOUR
    affected = [
        block for block in data["blocks"]
        if not block["done"]
        and not block["pinned"]
        and timestamp(block["start"]) >= limit
        and collides(timestamp(block["start"]), timestamp(block["end"]), [event])
    ]
    kept = [block for block in data["blocks"] if block not in affected]
    moved = []

    for block in sorted(affected, key=lambda row: row["start"]):
        task = task_for(data, block["id"])
        candidate = find_slot(data, task, kept + moved, limit, preferred=False)
        if candidate:
            candidate["note"] = (
                f"Moved from {block['start'][11:]} after {event['title']} changed."
            )
            moved.append(candidate)

    critical = len(affected) > 3 or len(moved) < len(affected)
    for candidate in moved:
        task = task_for(data, candidate["id"])
        original = next(row for row in affected if row["id"] == candidate["id"])
        days = (
            timestamp(candidate["start"]).date()
            - timestamp(original["start"]).date()
        ).days
        critical |= days > 2 or bool(
            task["due"] and candidate["end"][:10] > task["due"]
        )

    if critical:
        earliest_affected = min(timestamp(row["start"]) for row in affected)
        return {
            "kind": "proposal",
            "blocks": kept + moved,
            "affected": affected,
            "expires": iso(max(timestamp(data["now"]), earliest_affected - HOUR)),
        }

    data["blocks"] = kept + moved
    return None


def finish(data, task):
    task["done"] = True
    now = data["now"]
    block = next(
        (row for row in data["blocks"] if row["id"] == task["id"]),
        None,
    )

    if block and block["start"] < now:
        block.update(
            end=now,
            done=True,
            note="Completed. This block is kept in your history.",
        )
        elapsed = (timestamp(now) - timestamp(block["start"])) // timedelta(minutes=1)
        profile = data["learned"].setdefault(task["title"].casefold(), {})
        profile["minutes"] = min(480, max(5, elapsed))
    elif block:
        data["blocks"].remove(block)

    if data["question"] and data["question"].get("id") == task["id"]:
        data["question"] = None

    planned = {row["id"] for row in data["blocks"]}
    pending = sorted(data["tasks"], key=lambda row: row["due"] or "9999")
    for pending_task in pending:
        if not pending_task["done"] and pending_task["id"] not in planned:
            schedule(data, pending_task)


def check_clock(data):
    question = data["question"]
    if question and question["kind"] == "proposal" and question["expires"] < data["now"]:
        data["question"] = None

    if data["question"]:
        return

    for block in sorted(data["blocks"], key=lambda row: row["end"]):
        if block["done"] or block["end"] > data["now"]:
            continue

        next_check = data["checked"].get(block["id"], block["end"])
        if next_check and next_check <= data["now"]:
            data["question"] = {
                "kind": "check",
                "id": block["id"],
                "title": block["title"],
            }
            data["checked"][block["id"]] = None
            return


def edit(data, action, form):
    if data["step"] != "schedule":
        expected = {
            "connect": "connect",
            "allow": "allow",
            "rhythm": "rhythm",
            "calendars": "calendars",
            "ready": "open",
        }
        next_step = {
            "connect": "allow",
            "allow": "rhythm",
            "rhythm": "calendars",
            "calendars": "ready",
            "open": "schedule",
        }

        if action != expected[data["step"]]:
            abort(400)

        if action == "rhythm":
            rhythm = {key: form[key] for key in data["rhythm"]}
            for key in ("start", "end", "sleep_start", "sleep_end"):
                datetime.strptime(rhythm[key], "%H:%M")
            if rhythm["start"] >= rhythm["end"]:
                raise ValueError("Work hours must end after they start.")
            data["rhythm"] = rhythm

        if action == "calendars":
            data["selected"] = [
                name for name in form.getlist("calendar")
                if name in data["calendars"]
            ]
            for task in data["tasks"]:
                schedule(data, task)

        data["step"] = next_step[action]
        return

    proposal_open = data["question"] and data["question"]["kind"] == "proposal"
    if proposal_open and action in {"add", "adjust", "finish"}:
        raise ValueError("Respond to the proposal before editing tasks or time blocks.")

    if action == "add":
        title = form["title"].strip()
        profile = data["learned"].get(title.casefold(), {})
        minutes = int(form["minutes"] or profile.get("minutes", 45))
        if not title or not 5 <= minutes <= 480:
            raise ValueError("Enter a title and a duration between 5 and 480 minutes.")

        preferred = iso(timestamp(form["date"])) if form["date"] else ""
        if not preferred and "time" in profile:
            preferred = f"{data['now'][:10]}T{profile['time']}"

        task = {
            "id": uuid4().hex,
            "title": title,
            "details": form["details"].strip(),
            "minutes": minutes,
            "due": form["due"],
            "date": preferred,
            "done": False,
            "subtasks": [
                line.strip() for line in form["subtasks"].splitlines()
                if line.strip()
            ],
        }
        data["tasks"].append(task)
        schedule(data, task)

    elif action == "clock":
        new_time = iso(timestamp(form["now"]))
        if new_time < data["now"]:
            raise ValueError("The demo clock can only move forward.")
        data["now"] = new_time

    elif action == "event":
        if data["question"]:
            raise ValueError("Answer the open question before editing an event.")
        event = next(row for row in busy(data) if row["id"] == form["id"])
        end = iso(timestamp(form["end"]))
        if end <= event["start"]:
            raise ValueError("The event must end after it starts.")
        event["end"] = end
        data["question"] = repair(data, event)

    elif action == "adjust":
        block = next(
            row for row in data["blocks"]
            if row["id"] == form["id"] and not row["done"]
        )
        start = timestamp(form["start"])
        end = timestamp(form["end"])
        minutes = (end - start) // timedelta(minutes=1)
        others = busy(data) + [row for row in data["blocks"] if row != block]

        if not 5 <= minutes <= 480 or collides(start, end, others):
            raise ValueError(
                "Choose an available time and a duration between 5 and 480 minutes."
            )

        task = task_for(data, block["id"])
        task["minutes"] = minutes
        start_time = iso(start)[11:]
        data["learned"][task["title"].casefold()] = {
            "minutes": minutes,
            "time": start_time,
        }
        block.update(
            start=iso(start),
            end=iso(end),
            pinned=True,
            note=f"Preference saved: {start_time} for {minutes} min.",
        )

    elif action == "finish":
        task = task_for(data, form["id"])
        if task and not task["done"]:
            finish(data, task)

    elif action == "answer":
        question = data["question"]
        answer = form["answer"]

        if not question or answer not in {"yes", "no", "maybe", "15", "30", "60"}:
            abort(400)

        data["question"] = None
        if question["kind"] == "proposal":
            if answer == "yes":
                data["blocks"] = question["blocks"]
            elif answer == "maybe":
                earliest = timestamp(data["now"]) + 2 * HOUR
                alternative = [
                    row for row in data["blocks"]
                    if row not in question["affected"]
                ]
                for old in question["affected"]:
                    block = find_slot(
                        data, task_for(data, old["id"]), alternative,
                        earliest, preferred=False,
                    )
                    if block:
                        alternative.append(block)
                data["question"] = dict(question, blocks=alternative)
        else:
            task = task_for(data, question["id"])
            if answer == "yes":
                finish(data, task)
            elif answer == "maybe":
                data["checked"][task["id"]] = iso(
                    timestamp(data["now"]) + timedelta(minutes=15)
                )
            else:
                extra = 30 if answer == "no" else int(answer)
                old = next(row for row in data["blocks"] if row["id"] == task["id"])
                end = timestamp(data["now"]) + timedelta(minutes=extra)
                others = busy(data) + [row for row in data["blocks"] if row != old]
                if collides(timestamp(old["end"]), end, others):
                    raise ValueError(
                        "The extra time overlaps another block. "
                        "Adjust the time in the schedule."
                    )
                old["end"] = iso(end)
                data["checked"][task["id"]] = old["end"]
    else:
        abort(400)

    check_clock(data)


@app.route("/", methods=["GET", "POST"])
def index():
    with LOCK:
        data = load()
        error = None

        if request.method == "POST":
            try:
                edit(data, request.form["action"], request.form)
            except (ValueError, StopIteration) as exc:
                data = load()
                error = str(exc) or "Record not found."
            else:
                save(data)
                return redirect(url_for("index"), code=303)

        rows = sorted(busy(data) + data["blocks"], key=lambda row: row["start"])
        page = render_template("index.html", data=data, rows=rows, error=error)
        return page, 400 if error else 200


if __name__ == "__main__":
    app.run()