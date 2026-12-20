# Trading 212 rebalancer

Keeps chosen stocks or ETFs in a Trading 212 **Invest** account at target
weights, using the official Trading 212 API (beta). Trading 212 has marked
the API's pie endpoints as deprecated, so this script rebalances your actual
holdings and does not use pies.

**It is a dry run by default.** It prints the orders it would place and only
sends them when you add `--execute`. On a live account it also asks you to type
`yes`, unless you pass `--yes`.

## Safety rails

- No order is bigger than `max_order_value`, which is £100 in the example config.
  Big gaps close over several runs.
- It only trades tickers listed in `targets`. Other holdings are left alone and not counted.
- It only buys with cash that's free right now, minus `cash_buffer`. Money from
  sells is used on the next run.
- It skips any ticker that already has a pending order, so a rerun can't stack orders.
- It never sells more than the shares available to trade.
- It never retries a failed order request, because Trading 212's order endpoint isn't idempotent.
- At most `max_orders_per_run` orders per run.

## Setup (Python 3.9+, no extra packages)

1. In Trading 212, go to **Settings → API (Beta)** and generate a key. It needs
   permission to read the account, portfolio and orders and to execute
   orders. Copy the key and the secret.
2. Copy `.env.example` to `.env` and fill it in. `T212_ENV=demo` tests against
   the practice account first.
3. Find the Trading 212 ticker codes for the holdings you want:
   `python3 rebalance.py --find "S&P 500"`
4. Copy `config.example.json` to `config.json` and set `targets`. The weights
   must add up to 1. The example tickers are placeholders, not a recommendation.
5. Dry run: `python3 rebalance.py`
6. When the plan looks right: `python3 rebalance.py --execute`

## Scheduling

Run it on weekdays during market hours. Market orders placed outside hours
are queued for the next open.

- **macOS/Linux:** run `crontab -e`, then add for example
  `35 14 * * 1-5 cd /path/to/trading212-rebalancer && /usr/bin/python3 rebalance.py --execute --yes`
- **Windows:** use Task Scheduler to run `python rebalance.py --execute --yes`
  in this folder.

Each run is logged to `rebalance.log`.

## Settings (`config.json`)

| key | meaning |
| --- | --- |
| `targets` | ticker → weight, adding up to 1 |
| `drift_threshold` | only trade a ticker when its weight is off by this much (0.05 = 5 points) |
| `max_order_value` | most value per order, in account currency |
| `min_order_value` | ignore orders smaller than this |
| `max_orders_per_run` | cap on orders per run |
| `cash_buffer` | cash that's never spent |
| `quantity_decimals` | fractional-share decimals orders are rounded down to |
| `allow_sells` | `false` = only buy, rebalancing with new cash |

## Limitations

- The API has no price quote endpoint. A target ticker you don't hold yet has
  no price, so the script tells you to buy a first slice by hand.
- Orders are market orders, so the fill price can differ from the estimate.
- The API is in beta, and Trading 212 can change it.
- Tests: `python3 -m unittest` (no network).
