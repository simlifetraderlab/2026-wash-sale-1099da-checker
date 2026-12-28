#!/usr/bin/env python3
"""FIFO realized gain/loss for a crypto trade CSV, compared with 1099-DA totals.

Trade CSV columns: date, symbol, action (BUY/SELL), qty, price.
Optional column: fees (or fee). Dates may be YYYY-MM-DD or an ISO timestamp.

1099-DA CSV: a totals row or one row per disposal. Recognized columns include
proceeds / gross_proceeds, cost_basis / basis, and gain_loss. If the form has
no basis column, only proceeds are compared.

FIFO is applied per symbol across the whole file. With --year, only disposals
in that calendar year are included in the computed totals.

Not tax or legal advice.
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import sys
from collections import defaultdict, deque
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Deque, Dict, List, Optional, Tuple

CENT = Decimal("0.01")
QTY_EPS = Decimal("0.0000000001")

BUY_WORDS = {"BUY", "BOUGHT", "B"}
SELL_WORDS = {"SELL", "SOLD", "S"}


class CheckError(Exception):
    """User-facing input error."""


def money(value: Decimal) -> str:
    return str(value.quantize(CENT, rounding=ROUND_HALF_UP))


def parse_decimal(value: str, field_name: str, line: int) -> Decimal:
    text = (value or "").strip().replace("$", "").replace(",", "")
    if text.startswith("(") and text.endswith(")"):
        text = "-" + text[1:-1]
    if text == "":
        raise CheckError("Line %d: missing %s." % (line, field_name))
    try:
        return Decimal(text)
    except InvalidOperation:
        raise CheckError("Line %d: invalid %s %r." % (line, field_name, value))


def parse_optional_decimal(value: str) -> Optional[Decimal]:
    text = (value or "").strip().replace("$", "").replace(",", "")
    if text in ("", "--", "-", "N/A", "n/a"):
        return None
    if text.startswith("(") and text.endswith(")"):
        text = "-" + text[1:-1]
    try:
        return Decimal(text)
    except InvalidOperation:
        return None


def parse_date(value: str, line: int) -> dt.date:
    text = (value or "").strip()
    if text.endswith("Z"):
        text = text[:-1]
    if "T" in text:
        text = text.split("T", 1)[0]
    elif " " in text:
        text = text.split(" ", 1)[0]
    for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%m/%d/%y", "%Y/%m/%d"):
        try:
            return dt.datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    raise CheckError("Line %d: invalid date %r. Use YYYY-MM-DD." % (line, value))


def _header_map(fieldnames: Optional[List[str]]) -> Dict[str, str]:
    if not fieldnames:
        raise CheckError("CSV has no header row.")
    mapping = {}
    for name in fieldnames:
        if name is None:
            continue
        key = " ".join(name.strip().lower().replace("_", " ").split())
        mapping[key] = name
    return mapping


def _pick(mapping: Dict[str, str], *names: str) -> Optional[str]:
    for name in names:
        key = " ".join(name.strip().lower().replace("_", " ").split())
        if key in mapping:
            return mapping[key]
    return None


@dataclass
class Trade:
    date: dt.date
    symbol: str
    action: str
    qty: Decimal
    price: Decimal
    fees: Decimal
    seq: int
    line: int


@dataclass
class Lot:
    qty: Decimal
    unit_cost: Decimal


@dataclass
class Disposal:
    date: dt.date
    symbol: str
    qty: Decimal
    proceeds: Decimal
    basis: Decimal

    @property
    def gain(self) -> Decimal:
        return self.proceeds - self.basis


def read_trades(path: str) -> List[Trade]:
    try:
        handle = open(path, newline="", encoding="utf-8-sig")
    except OSError as exc:
        raise CheckError("Cannot read %s: %s" % (path, exc))
    with handle:
        reader = csv.DictReader(handle)
        mapping = _header_map(reader.fieldnames)
        col_date = _pick(mapping, "date", "timestamp", "trade date", "datetime")
        col_symbol = _pick(mapping, "symbol", "asset", "ticker")
        col_action = _pick(mapping, "action", "side")
        col_qty = _pick(mapping, "qty", "quantity")
        col_price = _pick(mapping, "price", "unit price usd", "unit_price_usd", "price usd")
        col_fees = _pick(mapping, "fees", "fee", "fee usd", "fee_usd")
        missing = [
            label
            for label, col in (
                ("date", col_date),
                ("symbol", col_symbol),
                ("action", col_action),
                ("qty", col_qty),
                ("price", col_price),
            )
            if col is None
        ]
        if missing:
            raise CheckError(
                "Trade CSV is missing required column(s): %s. Expected date,symbol,action,qty,price."
                % ", ".join(missing)
            )
        trades: List[Trade] = []
        for index, row in enumerate(reader, start=2):
            if not any((value or "").strip() for value in row.values()):
                continue
            action_raw = (row.get(col_action) or "").strip().upper()
            if action_raw in BUY_WORDS:
                action = "BUY"
            elif action_raw in SELL_WORDS:
                action = "SELL"
            else:
                raise CheckError(
                    "Line %d: action must be BUY or SELL, got %r." % (index, action_raw)
                )
            symbol = (row.get(col_symbol) or "").strip().upper()
            if not symbol:
                raise CheckError("Line %d: missing symbol." % index)
            qty = parse_decimal(row.get(col_qty) or "", "qty", index)
            price = parse_decimal(row.get(col_price) or "", "price", index)
            fees = Decimal("0")
            if col_fees and (row.get(col_fees) or "").strip():
                fees = parse_decimal(row.get(col_fees) or "", "fees", index)
            if qty <= 0:
                raise CheckError("Line %d: qty must be positive." % index)
            if price < 0 or fees < 0:
                raise CheckError("Line %d: price and fees cannot be negative." % index)
            trades.append(
                Trade(
                    date=parse_date(row.get(col_date) or "", index),
                    symbol=symbol,
                    action=action,
                    qty=qty,
                    price=price,
                    fees=fees,
                    seq=len(trades),
                    line=index,
                )
            )
    if not trades:
        raise CheckError("Trade CSV has no rows.")
    trades.sort(key=lambda item: (item.date, item.seq))
    return trades


def fifo_disposals(trades: List[Trade]) -> Tuple[List[Disposal], List[str]]:
    books: Dict[str, Deque[Lot]] = defaultdict(deque)
    disposals: List[Disposal] = []
    warnings: List[str] = []
    for trade in trades:
        if trade.action == "BUY":
            unit_cost = trade.price + (trade.fees / trade.qty)
            books[trade.symbol].append(Lot(qty=trade.qty, unit_cost=unit_cost))
            continue
        remaining = trade.qty
        fee_per_unit = trade.fees / trade.qty
        matched_qty = Decimal("0")
        basis = Decimal("0")
        queue = books[trade.symbol]
        while remaining > QTY_EPS and queue:
            lot = queue[0]
            take = min(remaining, lot.qty)
            basis += take * lot.unit_cost
            lot.qty -= take
            remaining -= take
            matched_qty += take
            if lot.qty <= QTY_EPS:
                queue.popleft()
        if matched_qty > QTY_EPS:
            proceeds = matched_qty * trade.price - matched_qty * fee_per_unit
            disposals.append(
                Disposal(
                    date=trade.date,
                    symbol=trade.symbol,
                    qty=matched_qty,
                    proceeds=proceeds,
                    basis=basis,
                )
            )
        if remaining > QTY_EPS:
            warnings.append(
                "Line %d: SELL %s %s exceeds earlier BUY lots by %s; unmatched quantity was excluded from FIFO totals."
                % (trade.line, trade.symbol, trade.qty, remaining)
            )
    return disposals, warnings


@dataclass
class ReportedTotals:
    proceeds: Optional[Decimal]
    basis: Optional[Decimal]
    gain: Optional[Decimal]
    rows: int
    basis_rows: int
    gain_rows: int


def read_1099da(path: str, year: Optional[int]) -> ReportedTotals:
    try:
        handle = open(path, newline="", encoding="utf-8-sig")
    except OSError as exc:
        raise CheckError("Cannot read %s: %s" % (path, exc))
    with handle:
        reader = csv.DictReader(handle)
        mapping = _header_map(reader.fieldnames)
        col_proceeds = _pick(
            mapping,
            "proceeds",
            "gross proceeds",
            "proceeds usd",
            "total proceeds",
            "1d proceeds",
        )
        col_basis = _pick(
            mapping,
            "cost basis",
            "cost or other basis",
            "basis",
            "cost basis usd",
        )
        col_gain = _pick(mapping, "gain loss", "gain or loss", "gain/loss", "realized gain")
        col_date = _pick(mapping, "date", "date sold", "sold date", "timestamp")
        if col_proceeds is None and col_gain is None and col_basis is None:
            raise CheckError(
                "1099-DA CSV needs a proceeds column (and optionally cost basis and gain/loss)."
            )
        proceeds = Decimal("0")
        basis = Decimal("0")
        gain = Decimal("0")
        rows = 0
        proceeds_rows = 0
        basis_rows = 0
        gain_rows = 0
        for index, row in enumerate(reader, start=2):
            if not any((value or "").strip() for value in row.values()):
                continue
            if year is not None and col_date and (row.get(col_date) or "").strip():
                if parse_date(row.get(col_date) or "", index).year != year:
                    continue
            rows += 1
            if col_proceeds:
                value = parse_optional_decimal(row.get(col_proceeds) or "")
                if value is not None:
                    proceeds += value
                    proceeds_rows += 1
            if col_basis:
                value = parse_optional_decimal(row.get(col_basis) or "")
                if value is not None:
                    basis += value
                    basis_rows += 1
            if col_gain:
                value = parse_optional_decimal(row.get(col_gain) or "")
                if value is not None:
                    gain += value
                    gain_rows += 1
    if rows == 0:
        raise CheckError("1099-DA CSV has no rows in scope.")
    return ReportedTotals(
        proceeds=proceeds if proceeds_rows else None,
        basis=basis if basis_rows else None,
        gain=gain if gain_rows else None,
        rows=rows,
        basis_rows=basis_rows,
        gain_rows=gain_rows,
    )


def build_report(
    trades_path: str,
    form_path: Optional[str],
    year: Optional[int],
    reported_proceeds: Optional[Decimal],
    reported_basis: Optional[Decimal],
    reported_gain: Optional[Decimal],
) -> str:
    trades = read_trades(trades_path)
    disposals, warnings = fifo_disposals(trades)
    in_scope = [item for item in disposals if year is None or item.date.year == year]
    proceeds = sum((item.proceeds for item in in_scope), Decimal("0"))
    basis = sum((item.basis for item in in_scope), Decimal("0"))
    gain = proceeds - basis

    reported = None
    if form_path:
        reported = read_1099da(form_path, year)
    if reported_proceeds is not None or reported_basis is not None or reported_gain is not None:
        reported = ReportedTotals(
            proceeds=reported_proceeds if reported_proceeds is not None else (reported.proceeds if reported else None),
            basis=reported_basis if reported_basis is not None else (reported.basis if reported else None),
            gain=reported_gain if reported_gain is not None else (reported.gain if reported else None),
            rows=reported.rows if reported else 0,
            basis_rows=reported.basis_rows if reported else 0,
            gain_rows=reported.gain_rows if reported else 0,
        )

    by_symbol: Dict[str, List[Decimal]] = {}
    for item in in_scope:
        bucket = by_symbol.setdefault(item.symbol, [Decimal("0"), Decimal("0"), Decimal("0")])
        bucket[0] += item.proceeds
        bucket[1] += item.basis
        bucket[2] += item.gain

    lines = [
        "Crypto FIFO vs 1099-DA check",
        "Trades: %s" % trades_path,
        "Tax year: %s" % (year if year is not None else "all disposal dates"),
        "Disposals in scope: %d" % len(in_scope),
        "",
        "FIFO realized totals",
        "Proceeds: %s" % money(proceeds),
        "Cost basis: %s" % money(basis),
        "Gain/loss: %s" % money(gain),
        "",
    ]
    if by_symbol:
        lines.append("By symbol")
        lines.append("symbol  proceeds        basis           gain_loss")
        for symbol in sorted(by_symbol):
            p, b, g = by_symbol[symbol]
            lines.append("%-6s  %14s  %14s  %14s" % (symbol, money(p), money(b), money(g)))
        lines.append("")

    if reported is None:
        lines.append("No 1099-DA totals were provided, so no difference was computed.")
        lines.append("Pass a 1099-DA CSV or --reported-proceeds.")
    else:
        lines.append("1099-DA comparison")
        if form_path:
            lines.append("Form file: %s (%d row(s) in scope)" % (form_path, reported.rows))
        lines.append("item        computed        reported        difference (computed - reported)")
        pairs = (
            ("proceeds", proceeds, reported.proceeds),
            ("cost basis", basis, reported.basis),
            ("gain/loss", gain, reported.gain),
        )
        any_diff = False
        compared = False
        for label, computed, reported_value in pairs:
            if reported_value is None:
                lines.append("%-10s  %14s  %14s  %s" % (label, money(computed), "not reported", "n/a"))
                continue
            compared = True
            diff = computed - reported_value
            if abs(diff) >= CENT:
                any_diff = True
            lines.append(
                "%-10s  %14s  %14s  %s"
                % (label, money(computed), money(reported_value), money(diff))
            )
        lines.append("")
        if not compared:
            lines.append("The 1099-DA input did not contain a numeric total to compare.")
        elif any_diff:
            lines.append("Difference found: at least one compared total differs by $0.01 or more.")
        else:
            lines.append("No difference of $0.01 or more on the compared totals.")
        if reported.basis is None:
            lines.append(
                "Cost basis was not reported. Some 1099-DA forms show gross proceeds only; compare proceeds in that case."
            )

    lines.extend(
        [
            "",
            "Method: FIFO per symbol. Buy fees are added to basis. Sell fees reduce proceeds.",
            "Not modeled: transfers, staking rewards, crypto-to-crypto swaps unless recorded as USD BUY/SELL rows,",
            "specific-lot identification, and wallet-by-wallet basis.",
            "Not tax or legal advice.",
        ]
    )
    if warnings:
        lines.append("")
        lines.append("Warnings")
        lines.extend(warnings)
    return "\n".join(lines) + "\n"


def _cli_decimal(value: Optional[str], name: str) -> Optional[Decimal]:
    if value is None:
        return None
    parsed = parse_optional_decimal(value)
    if parsed is None:
        raise CheckError("Invalid %s %r." % (name, value))
    return parsed


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Compute FIFO crypto realized totals and compare them with 1099-DA totals."
    )
    parser.add_argument("trades_csv", help="Crypto trades CSV: date,symbol,action,qty,price")
    parser.add_argument("form_csv", nargs="?", help="Optional 1099-DA CSV with proceeds totals")
    parser.add_argument("--year", type=int, help="Only include disposals in this calendar year")
    parser.add_argument("--reported-proceeds", help="1099-DA gross proceeds total")
    parser.add_argument("--reported-basis", help="1099-DA cost basis total, if reported")
    parser.add_argument("--reported-gain", help="1099-DA gain/loss total, if reported")
    args = parser.parse_args(argv)
    try:
        report = build_report(
            args.trades_csv,
            args.form_csv,
            args.year,
            _cli_decimal(args.reported_proceeds, "--reported-proceeds"),
            _cli_decimal(args.reported_basis, "--reported-basis"),
            _cli_decimal(args.reported_gain, "--reported-gain"),
        )
    except CheckError as exc:
        print("Error: %s" % exc, file=sys.stderr)
        return 2
    sys.stdout.write(report)
    return 0


if __name__ == "__main__":
    sys.exit(main())
