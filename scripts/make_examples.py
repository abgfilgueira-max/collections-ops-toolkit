"""Generate the synthetic example files in examples/ (20 rows each, fixed seed).

Everything is invented: names are combined at random from the public given-name
list and a short list of common surnames, phones use a fictional 999 range,
mails use the reserved example.com domain, and accounts are sequential codes.
"""
import csv
import datetime as dt
import random
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "examples"
SURNAMES = ["GOMEZ", "PEREZ", "RODRIGUEZ", "FERNANDEZ", "LOPEZ", "MARTINEZ", "SANCHEZ", "ROMERO",
            "TORRES", "RUIZ", "DIAZ", "ALVAREZ", "MORENO", "MUNOZ", "DE LA FUENTE", "DEL VALLE"]


def given_names():
    names = []
    for line in (ROOT / "data" / "first_names.txt").read_text(encoding="utf-8").splitlines():
        line = line.split("#", 1)[0].strip()
        if line:
            names.append(line)
    return names


def main(seed=7, rows=20):
    rnd = random.Random(seed)
    first = given_names()
    OUT.mkdir(exist_ok=True)
    people = []
    for i in range(1, rows + 1):
        people.append({
            "account": f"ACC{i:04d}",
            "holder": f"{rnd.choice(SURNAMES)} {rnd.choice(first)} {rnd.choice(first)}",
            "phone": f"999{rnd.randint(0, 9999999):07d}",
            "mail": f"person{i:02d}@example.com",
        })

    with open(OUT / "names.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["account", "holder"])
        for p in people:
            w.writerow([p["account"], p["holder"]])

    with open(OUT / "campaign_recipients.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["account", "destination", "name", "portfolio"])
        for p in people:
            w.writerow([p["account"], p["phone"], p["holder"].split()[-1].title(), rnd.choice(["portfolio_a", "portfolio_b"])])

    statuses = ["Pending"] * 12 + ["Overdue"] * 4 + ["Cancelled"] * 4
    rnd.shuffle(statuses)
    base = dt.date(2026, 1, 12)
    with open(OUT / "promise_export.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["Product number", "Phone (registry)", "Contact phone", "Promise date", "Amount",
                    "Status", "Registered", "Channel", "Direction", "Type"])
        for p, status in zip(people, statuses):
            registered = base + dt.timedelta(days=rnd.randint(0, 2))
            chat = rnd.random() < 0.3
            w.writerow([p["account"], p["phone"], "" if chat else p["phone"],
                        (registered + dt.timedelta(days=rnd.randint(1, 9))).isoformat(),
                        rnd.randint(20, 900) * 50, status, registered.isoformat(),
                        "Chat" if chat else "Call", "inbound" if chat else "outbound", "Single payment"])


if __name__ == "__main__":
    main()
