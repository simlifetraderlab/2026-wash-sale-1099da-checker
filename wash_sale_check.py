#!/usr/bin/env python3
"""Lightweight screen for possible US wash sales in a broker trade CSV.

Reads columns: date, symbol, action (BUY/SELL), qty, price.
Optional column: fees (or fee).

Flags loss sales where the same symbol was bought within 30 calendar days
before or after the sale, including windows that cross December into January.

This is a screening aid, not a Form 8949 preparer.
Not tax or legal advice.
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import sys
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Dict, List, Optional, Tuple

WINDOW_DAYS = 30
CENT = Decimal("0.01")
QTY_EPS = Decimal("0.00000001")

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


def parse_date(value: str, line: int) -> dt.date:
    text = (value or "").strip()
    if "T" in text:
        text = text.split("T", 1)[0]
    elif " " in text and ":" in text:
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
        mapping[name.strip().lower()] = name
    return mapping


def _pick(mapping: Dict[str, str], *names: str) -> Optional[str]:
    for name in names:
        if name in mapping:
            return mapping[name]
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
    lot_id: int
    symbol: str
    buy_date: dt.date
    buy_seq: int
    qty_original: Decimal
    qty_remaining: Decimal
    unit_cost: Decimal
    consumed: List[Tuple[dt.date, int, Decimal]] = field(default_factory=list)


@dataclass
class Slice:
    slice_id: int
    symbol: str
    sell_date: dt.date
    sell_seq: int
    qty: Decimal
    proceeds: Decimal
    basis: Decimal
    lot_id: int
    buy_date: dt.date

    @property
    def gain(self) -> Decimal:
        return self.proceeds - self.basis


@dataclass
class WashFlag:
    slice: Slice
    replacement_qty: Decimal
    deferred_loss: Decimal
    allowed_loss: Decimal
    replacements: List[Tuple[dt.date, Decimal]]
    cross_year: bool


def read_trades(path: str) -> List[Trade]:
    try:
        handle = open(path, newline="", encoding="utf-8-sig")
    except OSError as exc:
        raise CheckError("Cannot read %s: %s" % (path, exc))
    with handle:
        reader = csv.DictReader(handle)
        mapping = _header_map(reader.fieldnames)
        col_date = _pick(mapping, "date", "trade_date", "trade date")
        col_symbol = _pick(mapping, "symbol", "ticker")
        col_action = _pick(mapping, "action", "side")
        col_qty = _pick(mapping, "qty", "quantity", "shares")
        col_price = _pick(mapping, "price", "trade_price", "trade price")
        col_fees = _pick(mapping, "fees", "fee", "commission")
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
                "CSV is missing required column(s): %s. Expected date,symbol,action,qty,price."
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
        raise CheckError("CSV has no trade rows.")
    trades.sort(key=lambda item: (item.date, item.seq))
    return trades


def match_fifo(trades: List[Trade]) -> Tuple[List[Lot], List[Slice], List[str]]:
    lots_by_symbol: Dict[str, List[Lot]] = {}
    all_lots: List[Lot] = []
    slices: List[Slice] = []
    warnings: List[str] = []
    next_lot = 1
    next_slice = 1
    for trade in trades:
        if trade.action == "BUY":
            unit_cost = trade.price + (trade.fees / trade.qty)
            lot = Lot(
                lot_id=next_lot,
                symbol=trade.symbol,
                buy_date=trade.date,
                buy_seq=trade.seq,
                qty_original=trade.qty,
                qty_remaining=trade.qty,
                unit_cost=unit_cost,
            )
            next_lot += 1
            lots_by_symbol.setdefault(trade.symbol, []).append(lot)
            all_lots.append(lot)
            continue

        remaining = trade.qty
        sell_fee_per_share = trade.fees / trade.qty
        queue = lots_by_symbol.setdefault(trade.symbol, [])
        while remaining > QTY_EPS and queue:
            lot = queue[0]
            take = min(remaining, lot.qty_remaining)
            proceeds = take * trade.price - take * sell_fee_per_share
            basis = take * lot.unit_cost
            slices.append(
                Slice(
                    slice_id=next_slice,
                    symbol=trade.symbol,
                    sell_date=trade.date,
                    sell_seq=trade.seq,
                    qty=take,
                    proceeds=proceeds,
                    basis=basis,
                    lot_id=lot.lot_id,
                    buy_date=lot.buy_date,
                )
            )
            next_slice += 1
            lot.qty_remaining -= take
            lot.consumed.append((trade.date, trade.seq, take))
            remaining -= take
            if lot.qty_remaining <= QTY_EPS:
                queue.pop(0)
        if remaining > QTY_EPS:
            warnings.append(
                "Line %d: SELL %s %s exceeds earlier BUY lots by %s; unmatched quantity was skipped."
                % (trade.line, trade.symbol, trade.qty, remaining)
            )
    return all_lots, slices, warnings


def _order(date: dt.date, seq: int) -> Tuple[dt.date, int]:
    return (date, seq)


def replacement_capacity(lot: Lot, sale: Slice) -> Decimal:
    """Shares from this buy that can replace the loss shares of sale.

    The shares closed by the loss sale itself are not replacements.
    A buy after the sale counts in full (a later disposal of those shares does
    not undo the acquisition). A buy before the sale counts only for shares
    still held after sales up to and including the loss sale.
    """
    buy_key = _order(lot.buy_date, lot.buy_seq)
    sale_key = _order(sale.sell_date, sale.sell_seq)
    if buy_key > sale_key:
        return lot.qty_original
    sold = Decimal("0")
    for sell_date, sell_seq, qty in lot.consumed:
        if _order(sell_date, sell_seq) <= sale_key:
            sold += qty
    held = lot.qty_original - sold
    return held if held > QTY_EPS else Decimal("0")


def find_wash_sales(lots: List[Lot], slices: List[Slice]) -> List[WashFlag]:
    lots_by_symbol: Dict[str, List[Lot]] = {}
    for lot in lots:
        lots_by_symbol.setdefault(lot.symbol, []).append(lot)
    used: Dict[int, Decimal] = {lot.lot_id: Decimal("0") for lot in lots}
    flags: List[WashFlag] = []
    loss_slices = [item for item in slices if item.gain < 0]
    loss_slices.sort(key=lambda item: (item.sell_date, item.sell_seq, item.slice_id))
    for sale in loss_slices:
        need = sale.qty
        taken: List[Tuple[dt.date, Decimal]] = []
        candidates = []
        for lot in lots_by_symbol.get(sale.symbol, []):
            if abs((lot.buy_date - sale.sell_date).days) > WINDOW_DAYS:
                continue
            capacity = replacement_capacity(lot, sale) - used[lot.lot_id]
            if capacity > QTY_EPS:
                candidates.append((lot.buy_date, lot.buy_seq, lot, capacity))
        candidates.sort(key=lambda item: (item[0], item[1]))
        replaced = Decimal("0")
        for _buy_date, _seq, lot, capacity in candidates:
            if need <= QTY_EPS:
                break
            take = min(need, capacity)
            used[lot.lot_id] += take
            replaced += take
            need -= take
            taken.append((lot.buy_date, take))
        if replaced <= QTY_EPS:
            continue
        loss = -sale.gain
        deferred = loss * replaced / sale.qty
        cross_year = any(buy_date.year != sale.sell_date.year for buy_date, _qty in taken)
        flags.append(
            WashFlag(
                slice=sale,
                replacement_qty=replaced,
                deferred_loss=deferred,
                allowed_loss=loss - deferred,
                replacements=taken,
                cross_year=cross_year,
            )
        )
    return flags


def build_report(path: str) -> Tuple[str, List[WashFlag], List[str]]:
    trades = read_trades(path)
    lots, slices, warnings = match_fifo(trades)
    flags = find_wash_sales(lots, slices)
    loss_total = sum((-item.gain for item in slices if item.gain < 0), Decimal("0"))
    deferred_total = sum((item.deferred_loss for item in flags), Decimal("0"))
    cross_total = sum((item.deferred_loss for item in flags if item.cross_year), Decimal("0"))
    lines = [
        "Wash-sale screen",
        "Input: %s" % path,
        "Trades read: %d" % len(trades),
        "Closed lot slices: %d" % len(slices),
        "Loss slices: %d" % sum(1 for item in slices if item.gain < 0),
        "Possible wash-sale slices: %d" % len(flags),
        "",
    ]
    if flags:
        lines.append(
            "symbol  sell_date   qty        realized_loss  repl_qty   deferred_loss  allowed_loss  cross_year  replacements"
        )
        for flag in flags:
            sale = flag.slice
            repl = "; ".join(
                "%s x %s" % (buy_date.isoformat(), qty) for buy_date, qty in flag.replacements
            )
            lines.append(
                "%-6s  %s  %-9s  %13s  %-9s  %13s  %12s  %-10s  %s"
                % (
                    sale.symbol,
                    sale.sell_date.isoformat(),
                    sale.qty,
                    money(-sale.gain),
                    flag.replacement_qty,
                    money(flag.deferred_loss),
                    money(flag.allowed_loss),
                    "yes" if flag.cross_year else "no",
                    repl,
                )
            )
        lines.append("")
    else:
        lines.append("No possible wash sales found under the rules below.")
        lines.append("")
    lines.extend(
        [
            "Deferred-loss summary",
            "Realized losses (FIFO, before wash-sale adjustment): %s" % money(loss_total),
            "Possible deferred (disallowed) loss: %s" % money(deferred_total),
            "Of which cross-year (replacement in a different calendar year): %s" % money(cross_total),
            "Losses not flagged by this screen: %s" % money(loss_total - deferred_total),
            "",
            "Rules used: same ticker only; window is 30 calendar days before through 30 calendar days after the sale;",
            "replacement shares are matched once, earliest acquisition first; partial replacements defer a proportional loss.",
            "Not checked: substantially identical securities with different tickers, options, IRAs, spouse or controlled-entity purchases,",
            "short sales, and broker-specific lot elections other than FIFO.",
            "Not tax or legal advice.",
        ]
    )
    if warnings:
        lines.append("")
        lines.append("Warnings")
        lines.extend(warnings)
    return "\n".join(lines) + "\n", flags, warnings


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Screen a broker CSV for possible wash sales and summarize deferred losses."
    )
    parser.add_argument("csv_path", help="Broker CSV with columns date,symbol,action,qty,price")
    args = parser.parse_args(argv)
    try:
        report, _flags, _warnings = build_report(args.csv_path)
    except CheckError as exc:
        print("Error: %s" % exc, file=sys.stderr)
        return 2
    sys.stdout.write(report)
    return 0


if __name__ == "__main__":
    sys.exit(main())
