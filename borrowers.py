"""Mock borrower records. Due dates are relative to today, so the data never goes stale."""

import csv
from datetime import date, timedelta
from pathlib import Path

CSV_PATH = Path(__file__).parent / "data" / "borrowers.csv"


def load_borrowers(today: date | None = None) -> list[dict]:
    today = today or date.today()
    # utf-8-sig also reads a file that was saved from Excel
    with CSV_PATH.open(encoding="utf-8-sig", newline="") as file:
        rows = list(csv.DictReader(file))

    borrowers = []
    for row in rows:
        due_in_days = int(row["due_in_days"])  # negative means overdue
        borrowers.append(
            {
                "ID": row["borrower_id"],
                "Name": row["name"],
                "DOB": row["dob"],
                "Loan Type": row["loan_type"],
                "EMI": row["emi_amount"],
                "Due Date": (today + timedelta(days=due_in_days)).isoformat(),
                "Days Overdue": -due_in_days if due_in_days < 0 else None,
                "Language": row["preferred_language"],
            }
        )
    return borrowers


def find_borrower(borrower_id: str) -> dict:
    for borrower in load_borrowers():
        if borrower["ID"] == borrower_id:
            return borrower
    raise ValueError(f"No borrower {borrower_id!r} in {CSV_PATH.name}")
