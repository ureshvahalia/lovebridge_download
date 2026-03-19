# LoveBridge Vugraph Tools

Python scripts for crawling and exporting bridge tournament data from
[vugraph.lovebridge.com](https://vugraph.lovebridge.com).

## Requirements

- Python 3.11+
- `pip install -r requirements.txt`

`websocket-client` is only needed for the `--recent` mode of `lovebridge_event.py`.

## Scripts

### lovebridge_board.py — single-board viewer

Fetches all tables for one board and writes `.txt`, `.pbn`, and `.lin` files.

```
py lovebridge_board.py "https://vugraph.lovebridge.com/screen/mbsz_2327213_1_1?screen=replay&ns=400345&board=5&round=1"
```

Also acts as a shared library imported by the other scripts.

### lovebridge_crawl.py — bulk session index

Crawls all archived sessions and writes a flat CSV index.

```
py lovebridge_crawl.py                                # basic index
py lovebridge_crawl.py --per-table                    # include per-table contract/result/lead
py lovebridge_crawl.py --per-table --workers 10       # parallel (default 5)
py lovebridge_crawl.py --limit 20                     # cap at 20 sessions (for testing)
```

Output: `lovebridge_deals.csv` (or `lovebridge_deals_by_table.csv` with `--per-table`).

### lovebridge_event.py — full auction/play export

Exports complete auction and play data to LIN, PBN, and CSV.

```
# Single session
py lovebridge_event.py "https://vugraph.lovebridge.com/screen/mbsz_2327213_1_1"

# All archived sessions (resume-safe)
py lovebridge_event.py --archive --skip-existing --workers 10

# Recently-closed sessions (requires websocket-client)
py lovebridge_event.py --recent --skip-existing --workers 10

# Both (default when no flag given)
py lovebridge_event.py --skip-existing --out results/ --workers 10
```

Output layout (under `--out`, default `output/`):
```
output/
  archive/{mid}.csv / .lin / .pbn
  recent/{mid}.csv  / .lin / .pbn
  lovebridge_full.csv               ← combined CSV for all sessions
```

## Output formats

| Format | Description |
|--------|-------------|
| CSV    | One row per board-at-table; columns for players, contract, lead, play sequence, score |
| LIN    | BBO LIN format; importable into BBO, BridgeBrowser, etc. |
| PBN    | PBN 2.1 format; importable into most bridge analysis tools |

See [DESIGN.md](DESIGN.md) for full API and format documentation.
