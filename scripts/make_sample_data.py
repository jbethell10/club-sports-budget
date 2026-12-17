"""Generate fake, deterministic sample CSVs in sample_data/. No real people or real money.

Run:  .venv/bin/python scripts/make_sample_data.py
"""
import csv
import random
from datetime import date, datetime, timedelta
from pathlib import Path

OUT = Path(__file__).resolve().parent.parent / "sample_data"
rng = random.Random(42)
MEMBERS = [f"Member {i:02d}" for i in range(1, 31)]


def money(cents: int) -> str:
    return f"{cents / 100:.2f}"


def main() -> None:
    OUT.mkdir(exist_ok=True)

    # ---- Grant Stanford (the university-held account): allocation in, bills out ----
    gs: list[tuple[date, str, int]] = [(date(2025, 9, 15), "ASSU ANNUAL GRANT ALLOCATION", 2_000_000)]
    for d, desc, lo, hi in [
        (date(2025, 9, 20), "INSURANCE PREMIUM CLUB SPORTS", 120_000, 120_000),
        (date(2025, 10, 4), "FIELD RENTAL STANFORD ATHLETICS", 30_000, 45_000),
        (date(2025, 10, 11), "FIELD RENTAL STANFORD ATHLETICS", 30_000, 45_000),
        (date(2025, 10, 18), "REFEREE FEES LEAGUE MATCH", 18_000, 26_000),
        (date(2025, 10, 25), "REFEREE FEES LEAGUE MATCH", 18_000, 26_000),
        (date(2025, 11, 7), "UNITED AIRLINES FALL TOURNAMENT", 90_000, 140_000),
        (date(2025, 11, 7), "MARRIOTT HOTEL FALL TOURNAMENT", 110_000, 160_000),
        (date(2025, 11, 8), "ENTERPRISE VAN RENTAL", 25_000, 40_000),
        (date(2026, 1, 24), "FIELD RENTAL STANFORD ATHLETICS", 30_000, 45_000),
        (date(2026, 2, 7), "REFEREE FEES LEAGUE MATCH", 18_000, 26_000),
        (date(2026, 2, 21), "REFEREE FEES LEAGUE MATCH", 18_000, 26_000),
        (date(2026, 3, 6), "RUGBY GEAR SUPPLIER BALLS AND KIT", 80_000, 150_000),
        (date(2026, 4, 3), "DELTA AIR LINES SPRING TOURNAMENT", 100_000, 150_000),
        (date(2026, 4, 3), "HILTON HOTEL SPRING TOURNAMENT", 120_000, 170_000),
        (date(2026, 4, 4), "ENTERPRISE VAN RENTAL", 25_000, 40_000),
        (date(2026, 4, 18), "FIELD RENTAL STANFORD ATHLETICS", 30_000, 45_000),
        (date(2026, 5, 2), "AMAZON MKTPLACE", 4_000, 9_000),  # vague on purpose
        (date(2026, 5, 9), "VENDOR 8841 PAYMENT", 15_000, 30_000),  # vague on purpose
    ]:
        gs.append((d, desc, -rng.randrange(lo, hi + 1, 100)))
    gs.append((date(2026, 5, 9), "VENDOR 8841 PAYMENT", gs[-1][2]))  # suspicious duplicate
    gs.append((date(2026, 5, 20), "REFEREE FEES LEAGUE MATCH", -240_000))  # anomaly: ~10x normal
    gs.sort(key=lambda r: r[0])
    with open(OUT / "grant_stanford.csv", "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["Date", "Description", "Debit", "Credit", "Reference"])
        for i, (d, desc, cents) in enumerate(gs, 1):
            w.writerow([d.strftime("%m/%d/%Y"), desc,
                        money(-cents) if cents < 0 else "", money(cents) if cents > 0 else "",
                        f"GS{1000 + i}"])

    # ---- Venmo: dues and fundraising in, reimbursements and small buys out ----
    vm: list[tuple[datetime, str, str, str, int]] = []   # when, note, from, to, cents (signed)
    for term_start in (date(2025, 9, 25), date(2026, 1, 20)):
        for m in MEMBERS:
            when = datetime.combine(term_start + timedelta(days=rng.randrange(0, 10)), datetime.min.time())
            vm.append((when.replace(hour=rng.randrange(8, 22)), "dues", m, "Demo Club", 6_000))
    for d, note, cents in [(date(2025, 10, 30), "bake sale proceeds", 28_000),
                           (date(2026, 3, 14), "alumni donation drive", 45_000)]:
        vm.append((datetime.combine(d, datetime.min.time()).replace(hour=12), note, "Alumni Friend", "Demo Club", cents))
    for d, note, to, cents in [(date(2025, 11, 9), "gas and tolls for tournament", "Member 07", -11_450),
                               (date(2025, 11, 9), "team dinner after tournament", "Member 12", -23_700),
                               (date(2026, 2, 14), "water jugs and first aid refill", "Member 03", -6_480),
                               (date(2026, 4, 5), "gas for tournament carpool", "Member 21", -13_020),
                               (date(2026, 4, 5), "team dinner after tournament", "Member 12", -25_100)]:
        vm.append((datetime.combine(d, datetime.min.time()).replace(hour=19), note, "Demo Club", to, cents))
    vm.sort(key=lambda r: r[0])
    with open(OUT / "venmo.csv", "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["Datetime", "Type", "Note", "From", "To", "Amount (total)"])
        for when, note, frm, to, cents in vm:
            sign = "-" if cents < 0 else "+"
            w.writerow([when.isoformat(), "Payment", note, frm, to, f"{sign} ${abs(cents) / 100:,.2f}"])
    print(f"wrote {len(gs)} Grant Stanford rows and {len(vm)} Venmo rows to {OUT}")


if __name__ == "__main__":
    main()
