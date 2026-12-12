"""SQLite history and data-quality checks for NSE collection runs."""
import csv
import hashlib
import json
import re
import sqlite3
from collections import Counter
from pathlib import Path

NUMERIC_FIELDS = {
    "open": ("today_open", "open"),
    "high": ("today_high", "high"),
    "low": ("today_low", "low"),
    "close": ("today_close", "close"),
    "price": ("ltp", "price", "last traded price"),
    "previous_close": ("prev_price", "previous close"),
    "volume": ("volume",),
    "change": ("change",),
}
SCHEMA = """
PRAGMA foreign_keys = ON;
CREATE TABLE IF NOT EXISTS collections (
    collection_id TEXT PRIMARY KEY,
    attempted_at TEXT NOT NULL,
    status TEXT NOT NULL,
    error_count INTEGER NOT NULL,
    manifest_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS instruments (
    instrument_id INTEGER PRIMARY KEY,
    exchange TEXT NOT NULL,
    external_id TEXT NOT NULL,
    symbol TEXT,
    issuer TEXT,
    instrument_type TEXT NOT NULL,
    isin TEXT,
    UNIQUE(exchange, external_id)
);
CREATE TABLE IF NOT EXISTS raw_observations (
    observation_id INTEGER PRIMARY KEY,
    collection_id TEXT NOT NULL REFERENCES collections(collection_id),
    source_file TEXT NOT NULL,
    row_number INTEGER NOT NULL,
    observed_at TEXT,
    market_date TEXT,
    instrument_id INTEGER REFERENCES instruments(instrument_id),
    payload_json TEXT NOT NULL,
    payload_hash TEXT NOT NULL,
    UNIQUE(collection_id, source_file, row_number)
);
CREATE TABLE IF NOT EXISTS analytical_observations (
    observation_id INTEGER PRIMARY KEY REFERENCES raw_observations(observation_id),
    symbol TEXT,
    market_date TEXT,
    observed_at TEXT,
    open REAL,
    high REAL,
    low REAL,
    close REAL,
    price REAL,
    previous_close REAL,
    volume REAL,
    change REAL
);
CREATE TABLE IF NOT EXISTS quality_issues (
    issue_id INTEGER PRIMARY KEY,
    observation_id INTEGER NOT NULL REFERENCES raw_observations(observation_id),
    code TEXT NOT NULL,
    severity TEXT NOT NULL,
    details TEXT NOT NULL,
    UNIQUE(observation_id, code)
);
CREATE INDEX IF NOT EXISTS raw_observations_market_date
    ON raw_observations(market_date);
CREATE INDEX IF NOT EXISTS quality_issues_code ON quality_issues(code);
"""


def _normalized(row):
    return {str(k).strip().lower(): (v or "").strip() for k, v in row.items() if k}


def _first(row, *names):
    normalized = _normalized(row)
    for name in names:
        value = normalized.get(name.lower(), "")
        if value:
            return value
    return ""


def _number(value):
    if value is None:
        return None
    value = str(value).strip().replace(",", "")
    if not value:
        return None
    try:
        result = float(value)
    except ValueError:
        return None
    return result if result == result and abs(result) != float("inf") else None


def _security_type(source_file, row):
    source = source_file.lower()
    description = " ".join(
        _first(row, field) for field in ("option", "company", "security", "name")
    )
    text = f"{source} {description}".lower()
    if "derivatives_statistics" in source:
        return "derivative"
    if "bonds_statistics" in source:
        return "bond"
    if "usp_statistics" in source:
        return "usp"
    if "etf" in text:
        return "etf"
    if "preference" in text or re.search(r"\bpref\b", text):
        return "preference_share"
    if "equity_statistics" in source:
        return "ordinary_share"
    return "unknown"


def _market_date(row, attempted_at):
    value = _first(row, "as_of", "trading_date")
    if value:
        return value
    return attempted_at[:10]


def _load_ticker_isins(data_dir):
    mapping = {}
    path = data_dir / "ticker_isin_map.csv"
    if path.exists():
        with path.open(newline="", encoding="utf-8-sig") as file:
            for row in csv.DictReader(file):
                symbol = (row.get("code") or "").strip()
                isin = (row.get("isin") or "").strip()
                if symbol and isin:
                    entry = {
                        "isin": isin,
                        "instrument_type": (row.get("instrument_type") or "").strip().lower(),
                    }
                    if entry not in mapping.setdefault(symbol, []):
                        mapping[symbol].append(entry)
    return mapping


def _manifest(run_dir):
    path = run_dir / "manifest.json"
    if not path.exists():
        return {"scraped_at": f"{run_dir.parent.name}T{run_dir.name}", "status": "failed",
                "errors": ["manifest.json is missing"], "entries": []}
    try:
        manifest = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(manifest, dict):
            return manifest
        raise ValueError("manifest must contain a JSON object")
    except (OSError, json.JSONDecodeError) as error:
        return {"scraped_at": f"{run_dir.parent.name}T{run_dir.name}", "status": "failed",
                "errors": [f"manifest.json could not be read: {error}"], "entries": []}
    except ValueError as error:
        return {"scraped_at": f"{run_dir.parent.name}T{run_dir.name}", "status": "failed",
                "errors": [str(error)], "entries": []}


def _is_complete(run_dir, manifest):
    status = manifest.get("status")
    if status and status != "complete":
        return False
    if manifest.get("errors"):
        return False
    ticker_file = run_dir / "api_v1_ticker.csv"
    if not ticker_file.exists():
        return False
    try:
        with ticker_file.open(newline="", encoding="utf-8-sig") as file:
            return any(_first(row, "issuer", "symbol", "ticker") for row in csv.DictReader(file))
    except (OSError, UnicodeError, csv.Error):
        return False


def import_run(run_dir, database_path):
    """Atomically register a run and its observations; repeated imports replace, not duplicate."""
    run_dir, database_path = Path(run_dir), Path(database_path)
    manifest = _manifest(run_dir)
    attempted_at = manifest.get("scraped_at") or f"{run_dir.parent.name}T{run_dir.name}"
    collection_id = f"{run_dir.parent.name}/{run_dir.name}"
    complete = _is_complete(run_dir, manifest)
    errors = list(manifest.get("errors") or [])
    if manifest.get("status") == "in_progress":
        errors.append("collection did not reach a final status")
    csv_data = {}
    if complete:
        try:
            for path in sorted(run_dir.glob("*.csv")):
                with path.open(newline="", encoding="utf-8-sig") as file:
                    csv_data[path] = list(csv.DictReader(file))
        except (OSError, UnicodeError, csv.Error) as error:
            errors.append(f"source CSV could not be read: {error}")
            complete = False
    if not complete and not errors:
        errors.append("collection is incomplete or ticker data is invalid")
    database_path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(database_path)
    try:
        connection.executescript(SCHEMA)
        with connection:
            connection.execute(
                """INSERT INTO collections VALUES (?, ?, ?, ?, ?)
                   ON CONFLICT(collection_id) DO UPDATE SET
                   attempted_at=excluded.attempted_at, status=excluded.status,
                   error_count=excluded.error_count, manifest_json=excluded.manifest_json""",
                (collection_id, attempted_at, "complete" if complete else "failed",
                 len(errors), json.dumps(manifest, sort_keys=True)),
            )
            previous = connection.execute(
                "SELECT observation_id FROM raw_observations WHERE collection_id=?",
                (collection_id,),
            ).fetchall()
            for (observation_id,) in previous:
                connection.execute("DELETE FROM quality_issues WHERE observation_id=?", (observation_id,))
                connection.execute("DELETE FROM analytical_observations WHERE observation_id=?", (observation_id,))
            connection.execute("DELETE FROM raw_observations WHERE collection_id=?", (collection_id,))

            if complete:
                ticker_isins = _load_ticker_isins(run_dir.parents[1])
                for path, rows in csv_data.items():
                    symbols = [_first(row, "issuer", "symbol", "ticker") for row in rows]
                    symbol_counts = Counter(symbol for symbol in symbols if symbol)
                    seen_hashes = set()
                    for row_number, row in enumerate(rows, start=2):
                        payload = json.dumps(row, sort_keys=True, ensure_ascii=False)
                        payload_hash = hashlib.sha256(payload.encode("utf-8")).hexdigest()
                        symbol = _first(row, "issuer", "symbol", "ticker")
                        isin = _first(row, "isin code", "isin")
                        source = path.name
                        security_type = _security_type(source, row)
                        ticker_file = source == "api_v1_ticker.csv"
                        if ticker_file and symbol_counts[symbol] == 1:
                            matches = ticker_isins.get(symbol, [])
                            if len(matches) == 1:
                                isin = isin or matches[0]["isin"]
                                security_type = matches[0]["instrument_type"] or security_type
                        external_id = isin or _first(
                            row, "security code", "security_code", "bond code", "contract code",
                            "security",
                        )
                        instrument_id = None
                        if external_id:
                            external_id = external_id.upper()
                            connection.execute(
                                """INSERT INTO instruments
                                   (exchange, external_id, symbol, issuer, instrument_type, isin)
                                   VALUES ('NSE', ?, ?, ?, ?, ?)
                                   ON CONFLICT(exchange, external_id) DO UPDATE SET
                                   symbol=COALESCE(excluded.symbol, instruments.symbol),
                                   issuer=COALESCE(excluded.issuer, instruments.issuer),
                                   instrument_type=CASE
                                       WHEN excluded.instrument_type != 'unknown'
                                       THEN excluded.instrument_type
                                       ELSE instruments.instrument_type END,
                                   isin=COALESCE(excluded.isin, instruments.isin)""",
                                (external_id, symbol or None,
                                 _first(row, "company", "issuer", "name") or None,
                                 security_type, isin or None),
                            )
                            instrument_id = connection.execute(
                                "SELECT instrument_id FROM instruments WHERE exchange='NSE' AND external_id=?",
                                (external_id,),
                            ).fetchone()[0]
                        cursor = connection.execute(
                            """INSERT INTO raw_observations
                               (collection_id, source_file, row_number, observed_at, market_date,
                                instrument_id, payload_json, payload_hash)
                               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                            (collection_id, path.name, row_number,
                             _first(row, "scraped_at") or attempted_at,
                             _market_date(row, attempted_at), instrument_id, payload, payload_hash),
                        )
                        observation_id = cursor.lastrowid
                        if payload_hash in seen_hashes:
                            _issue(connection, observation_id, "duplicate_observation", "warning",
                                   "Identical row occurs more than once in this source file.")
                        seen_hashes.add(payload_hash)
                        if ticker_file:
                            _check_ticker_row(
                                connection, observation_id, row, symbol,
                                symbol_counts[symbol] > 1,
                            )
                            values = {
                                field: _number(_first(row, *aliases))
                                for field, aliases in NUMERIC_FIELDS.items()
                            }
                            connection.execute(
                                """INSERT INTO analytical_observations
                                   (observation_id, symbol, market_date, observed_at, open, high, low,
                                    close, price, previous_close, volume, change)
                                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                                (observation_id, symbol or None, _market_date(row, attempted_at),
                                 _first(row, "scraped_at") or attempted_at,
                                 values["open"], values["high"], values["low"], values["close"],
                                 values["price"], values["previous_close"], values["volume"],
                                 values["change"]),
                            )
        return {"collection_id": collection_id, "status": "complete" if complete else "failed"}
    finally:
        connection.close()


def _issue(connection, observation_id, code, severity, details):
    connection.execute(
        "INSERT OR IGNORE INTO quality_issues(observation_id, code, severity, details) VALUES (?, ?, ?, ?)",
        (observation_id, code, severity, details),
    )


def _check_ticker_row(connection, observation_id, row, symbol, ambiguous_symbol):
    if not symbol:
        _issue(connection, observation_id, "missing_symbol", "error", "Ticker row has no symbol.")
    if not _first(row, "ltp", "price", "today_close"):
        _issue(connection, observation_id, "missing_price", "warning", "Ticker row has no current price.")
    missing = [
        key for key in ("open", "high", "low", "volume")
        if not _first(row, *NUMERIC_FIELDS[key])
    ]
    if missing:
        _issue(connection, observation_id, "missing_market_fields", "info",
               "Missing ticker fields: " + ", ".join(missing) + ".")
    fields = {
        key: _number(_first(row, *aliases))
        for key, aliases in NUMERIC_FIELDS.items()
    }
    for key in ("open", "high", "low", "price"):
        if _first(row, *NUMERIC_FIELDS[key]) and fields[key] is None:
            _issue(connection, observation_id, "invalid_numeric", "error",
                   f"{key} is not a finite number.")
    high, low = fields["high"], fields["low"]
    if high is not None and low is not None and high < low:
        _issue(connection, observation_id, "invalid_ohlc_range", "error",
               f"High ({high}) is below low ({low}).")
    if high is not None and low is not None:
        for name in ("open", "close", "price"):
            value = fields[name]
            if value is not None and not low <= value <= high:
                _issue(connection, observation_id, "ohlc_value_outside_range", "warning",
                       f"{name} ({value}) is outside low/high range ({low}, {high}).")
    previous, price = fields["previous_close"], fields["price"]
    if previous and price is not None and abs((price - previous) / previous) > 0.5:
        _issue(connection, observation_id, "suspicious_price_movement", "warning",
               f"Price moved more than 50% from previous close ({previous} to {price}).")
    if symbol and ambiguous_symbol:
        _issue(connection, observation_id, "ambiguous_symbol", "warning",
               f"Symbol {symbol} occurs more than once without a row-level security identifier.")
