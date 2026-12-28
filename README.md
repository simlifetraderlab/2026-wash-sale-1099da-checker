# 2026 wash-sale / 1099-DA checker

> **Before the December 31, 2026 year-end close**
>
> These scripts are a local, standard-library screen. If you want a hosted run, a fuller wash-sale / Form 8949 workbook, or someone to run the files for you:
>
> - Free Apify Actor, crypto 1099-DA FIFO/LIFO/HIFO reconciliation: https://apify.com/simlife-tools/crypto-1099da-fifo-hifo-tax-reconciler
> - Free Apify Actor, US stock wash-sale and Form 8949 reconciliation: https://apify.com/simlife-tools/us-tax-wash-sale-form8949-reconciler
> - Wash-Sale Radar PRO, $19: https://grokbotter661.gumroad.com/l/dpucmz
> - Done-for-you tax and script review, $49: https://grokbotter661.gumroad.com/l/ccjvza
>
> **Not tax or legal advice.** This repository does not prepare a tax return and does not decide what you may deduct.

Small offline checkers for two year-end CSV questions:

1. Did a stock sale at a loss have a purchase of the same ticker within 30 days, including a December sale followed by a January purchase?
2. Do FIFO realized crypto totals match the totals on a 1099-DA export?

Python 3.9+ and the standard library only. No network calls.

## Wash-sale screen

```bash
python3 wash_sale_check.py samples/broker_trades.csv
```

Required columns:

```text
date,symbol,action,qty,price
```

`action` is `BUY` or `SELL`. An optional `fees` column is included in basis and proceeds when present. `quantity` is accepted as an alias for `qty`.

The script matches closed lots with FIFO, then flags a loss slice when the same ticker was bought within 30 calendar days before or after the sale. Day 30 is inside the window. Day 31 is not.

What it reports:

- each possible wash-sale slice
- realized loss on that slice
- replacement quantity and replacement dates
- deferred (disallowed) loss and the portion not deferred
- whether the replacement is in a different calendar year
- a deferred-loss summary

Limits, so the output is not over-read:

- Same ticker only. It does not test "substantially identical" securities that trade under different symbols.
- It does not model options, IRA purchases, spouse or controlled-entity purchases, or short sales.
- The purchase that opened the shares being sold is not treated as a replacement. A later purchase, or an earlier separate purchase whose shares are still held, can be.
- Replacement shares are used once, earliest acquisition first. A partial replacement defers a proportional share of the loss.
- It does not adjust the replacement lot's basis or produce Form 8949.

A December loss with a January repurchase can still be a wash sale. The screen marks that case `cross_year`. It does not say how the deferred loss is reported.

## Crypto FIFO vs 1099-DA

```bash
python3 crypto_1099da_check.py samples/crypto_trades.csv samples/form_1099da.csv --year 2026
```

Trade columns are the same shape: `date,symbol,action,qty,price`, plus optional `fees`. Timestamps such as `2026-04-18T14:00:00Z` are accepted; the calendar date is used.

The 1099-DA file may be one totals row or one row per disposal. Recognized headers include `proceeds` (or `gross proceeds`), `cost_basis` (or `cost or other basis`), and `gain_loss`. If basis is blank, only proceeds are compared. You can also pass totals directly:

```bash
python3 crypto_1099da_check.py samples/crypto_trades.csv --year 2026 --reported-proceeds 31966.00
```

FIFO is per symbol. Buy fees are added to cost basis. Sell fees reduce proceeds. `--year` limits the realized totals to disposals in that year, while earlier buys still supply lots.

Not modeled: transfers, staking rewards, crypto-to-crypto swaps unless they are written as USD buy and sell rows, specific-lot identification, and separate basis per wallet.

The sample 1099-DA file matches proceeds and differs on cost basis, so the comparison prints a difference.

## Tests

```bash
python3 -m unittest discover -s tests -v
```

## License

MIT. See [LICENSE](LICENSE).

**Not tax or legal advice.**
