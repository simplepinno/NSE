"""Report collection completeness, weekday gaps, API schema changes, and quality failures."""
import argparse
import json
import sqlite3
from datetime import date, timedelta
from pathlib import Path


def build_report(database):
    connection = sqlite3.connect(database)
    connection.row_factory = sqlite3.Row
    try:
        collections = connection.execute(
            """SELECT collection_id, attempted_at, status, error_count, manifest_json
               FROM collections ORDER BY attempted_at, collection_id"""
        ).fetchall()
        issue_counts = {
            row["code"]: row["count"]
            for row in connection.execute(
                """SELECT code, COUNT(*) AS count FROM quality_issues
                   GROUP BY code ORDER BY code"""
            )
        }
        successful_dates = sorted({
            row["attempted_at"][:10] for row in collections
            if row["status"] == "complete" and len(row["attempted_at"]) >= 10
        })
        missing_weekdays = []
        if successful_dates:
            current = date.fromisoformat(successful_dates[0]) + timedelta(days=1)
            final = date.fromisoformat(successful_dates[-1])
            present = set(successful_dates)
            while current < final:
                if current.weekday() < 5 and current.isoformat() not in present:
                    missing_weekdays.append(current.isoformat())
                current += timedelta(days=1)

        schema_changes = []
        previous = {}
        for collection in collections:
            if collection["status"] != "complete":
                continue
            manifest = json.loads(collection["manifest_json"])
            for api, fields in sorted(manifest.get("api_schemas", {}).items()):
                current_fields = set(fields)
                if api in previous and previous[api]["fields"] != current_fields:
                    schema_changes.append({
                        "collection_id": collection["collection_id"],
                        "api": api,
                        "added_fields": sorted(current_fields - previous[api]["fields"]),
                        "removed_fields": sorted(previous[api]["fields"] - current_fields),
                    })
                previous[api] = {"fields": current_fields, "collection_id": collection["collection_id"]}

        return {
            "collections": {
                "total": len(collections),
                "complete": sum(row["status"] == "complete" for row in collections),
                "failed": sum(row["status"] != "complete" for row in collections),
                "with_errors": sum(row["error_count"] > 0 for row in collections),
            },
            "quality_issues": issue_counts,
            "candidate_missing_weekdays": missing_weekdays,
            "api_schema_changes": schema_changes,
        }
    finally:
        connection.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, default=Path("data/nse_history.sqlite3"))
    args = parser.parse_args()
    if not args.database.exists():
        parser.error(f"database does not exist: {args.database}")
    print(json.dumps(build_report(args.database), indent=2))


if __name__ == "__main__":
    main()
