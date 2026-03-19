# LoveBridge Vugraph — Design Document

## 1. Site Architecture

| Domain | Technology | Purpose |
|--------|-----------|---------|
| `www.lovebridge.com` | WordPress | Marketing site (SSL issues as of Mar 2026; not used) |
| `vugraph.lovebridge.com` | Vue.js SPA | Bridge tournament replay viewer |
| `stats.lovebridge.com` | Vaadin | Statistics app (not used) |

All data is served by a JSON REST API under `https://vugraph.lovebridge.com/api/archive/`.
CLOSED (recent) sessions are also pushed via a WebSocket STOMP feed.

---

## 2. Data Hierarchy

```
Tournament
  └─ Event               (e.g. "Open Teams")
       └─ Segment         (a phase of the tournament)
            └─ Mini-Session  (one scored session / flight)
                 └─ Board     (a specific deal — fixed hands, dealer, vulnerability)
                      └─ Board-at-table  (one NS/EW pairing playing that deal)
```

### miniSessionId

Format: `{serverId}_{segmentId}_{session}_{miniSession}`

Example: `mbsz_2327213_1_1`

- `serverId` — server name code (e.g. `mbsz`, `hkcba`)
- `segmentId` — numeric, identifies the segment within a tournament
- `session` — session number within the segment (usually `1`)
- `miniSession` — mini-session counter (usually `1`)

> **Multi-match sessions**: A single miniSessionId may represent an entire Swiss Teams round with multiple simultaneous matches. All matches share the same miniSessionId; the only way to enumerate them is to probe each registered team's watch stream (see §5).

---

## 3. API Endpoints

Base URL: `https://vugraph.lovebridge.com/api/archive/`

| Endpoint | Returns | Notes |
|----------|---------|-------|
| `miniSessions` | All archived sessions | `status == "ARCHIVED"` to filter |
| `boards/{miniSessionId}` | Board list for a session | `boardNumber`, `dealer`, `vulnerability`, DDS table |
| `registrations/{miniSessionId}` | Registered pairs or teams | `registrationId`, `name` |
| `board/{miniSessionId}/{boardNumber}` | Single board detail | Same as boards entry but includes hand distribution |
| `watch/{miniSessionId}/{nsRegistrationId}/{boardNumber}` | Event stream | Auction + play events for one board-at-table |
| `pair-frequencies/{miniSessionId}/{boardNumber}` | Per-table results | PAIR events only; always empty for TEAM events |
| `team-frequencies/{miniSessionId}/{boardNumber}` | Per-match results | TEAM events only; always empty for PAIR events |

### team-frequencies response

Each entry covers one HOME vs VISITING match and contains `openResult` and `closedResult`
sub-objects (one per room). Each result sub-object has `contract`, `decl`, `lead`, `result`,
`score`, and `replay` fields. **Lead is populated even when `replay=False`** — i.e. the
full card-by-card play was not recorded but the opening lead is still available.

```json
{
  "registrations": {"HOME": 400345, "VISITING": 400346},
  "openResult":   {"contract": "4S", "decl": "S", "lead": "HJ", "result": "+1", "score": 450, "replay": true},
  "closedResult": {"contract": "4S", "decl": "N", "lead": "D4", "result": "=",  "score": 420, "replay": false},
  "openReplay": true,
  "closedReplay": false
}
```

`HOME` team plays NS in the open room; `VISITING` team plays NS in the closed room.

### URL formats for the replay SPA

- **Session URL**: `/screen/{miniSessionId}` — loads the session browser
- **Replay URL**: `/screen/{serverId}/{segmentId}?screen=replay&ns={nsRegId}&board={boardNumber}&round={roundNumber}`

Round number is computed as:
```
round = firstRound + max(0, (boardNumber - firstBoard)) // boardsPerRound
```

### WebSocket STOMP feed (CLOSED sessions)

CLOSED (recently-finished) sessions are pushed via:
```
wss://vugraph.lovebridge.com/api/websocket
```

The `--recent` mode of `lovebridge_event.py` connects with a STOMP handshake, subscribes to
`/miniSessions`, collects all frames until the feed goes quiet, then processes each
`status == "CLOSED"` session the same way as archived ones.  Requires the `websocket-client`
package (`pip install websocket-client`).

---

## 4. Session Types

| Field | PAIR | TEAM |
|-------|------|------|
| `session.type` | `"PAIR"` | `"TEAM"` |
| `session.calcType` | `"MP"` | `"IMP"` |
| `pair-frequencies` API | Returns per-table data | Always returns `[]` |
| `team-frequencies` API | Always returns `[]` | Returns per-match data |
| Team names in watch | `pairs`/`regs` in FULL | `tmDto` in FULL |
| Tables per board | N tables (one per pair) | 2 tables (open + closed room) |
| Table IDs | `"1"`, `"2"`, … | `"o"` (open), `"c"` (closed) |
| Score unit | MPs | IMPs |

---

## 5. Watch Event Stream Format

Endpoint: `watch/{miniSessionId}/{nsRegId}/{boardNumber}`

Returns a list of typed event objects: `[{"tt": "<type>", "payload": {...}}, ...]`

### Event types

| `tt` | Key payload fields | Notes |
|------|--------------------|-------|
| `FULL` | `ps`, `pairs`, `regs`, `tmDto`, `bg`, `bd`, `bn`, `tr` | First event; full state snapshot |
| `END_AUCTION` | `suit`, `level`, `dec` (declarer dir), `pass` (`"t"`/`"f"`), `mod` | Summary of completed auction |
| `PLAY_CARD` | `c` = card code | One event per card played |
| `END_TRICK` | `wd` = winner direction | One per trick |
| `CLAIM` | `dir`, `tcount` (total NS tricks), `expl` | Claimer's statement |
| `CLAIM_ACCEPT` | — | Claim accepted |
| `END_GAME` | `trick` (declarer tricks), `value` (NS score), `uval` (IMP/MP), `unit` | Final result |

> **`END_GAME.trick`** is **declarer tricks** (not NS tricks as the field name suggests).
> For NS declarers this equals NS tricks; for EW declarers it equals EW tricks.
> Do NOT apply `13 - trick` for EW declarers.

> **`END_AUCTION.mod`** encodes doubled state: `""` = undoubled, `"D"` = doubled, `"R"` = redoubled.

### FULL event — key fields

| Field | PAIR events | TEAM events |
|-------|-------------|-------------|
| `pairs` | `{"N": "Pair Name", "E": "Pair Name"}` | absent |
| `regs` | `{"N": nsRegId, "E": ewRegId}` | absent |
| `tmDto` | absent | `{"hteam": {...}, "vteam": {...}, "himp": float, ...}` |
| `ps` | Player seating: `{"N": "name", "E": "name", "S": "name", "W": "name"}` | same |
| `bg` | Bid list (see §6) | same |
| `bd` | Hand distribution | same |
| `bn` | Board number | same |
| `tr` | Compact trick sequence (see below) | same — present when `replay=False` tables have cached play |

### FULL.tr — trick sequence (fallback play data)

When `PLAY_CARD` events are absent (e.g. `replay=False` tables), `tr` in the `FULL` event
may still hold a compact record of the play as a list of comma-separated strings:

```
"{leader},{card1},{card2},{card3},{card4},{winner}"   ← complete trick
"{leader},{card1},{card2},{card3},{card4}"            ← incomplete / claimed
```

Card codes use the same `{dir}{suit}{rank_int}` format as `PLAY_CARD.c`.
`_lead_from_tr()` and `_play_from_tr()` extract lead and play sequence from this.

### tmDto structure (TEAM events only)

```json
{
  "hteam": {"registrationId": 400345, "name": "Zimmermann", "bye": false},
  "vteam": {"registrationId": 400346, "name": "Brogeland", "bye": false},
  "himp": 12.5,
  "vimp": 7.5
}
```

`tmDto` is the **authoritative** source for short team names in TEAM events. The `registrations`
API returns long names (e.g. "Zimmermann (Captain: Marc Bompis)"); `tmDto.name` is the short
display name shown in the SPA.

### Card code format (`PLAY_CARD.c`)

`{dir}{suit}{rank_int}` — e.g.:
- `EC14` = East, Clubs, Ace (rank 14)
- `S2` (old format) — suit + rank (direction inferred from context; handled by `parse_card()`)

Rank integers: 2–9 literal, 10=Ten, 11=Jack, 12=Queen, 13=King, 14=Ace.

### Bid codes (`bg` array entries)

| Code | Meaning |
|------|---------|
| `P` | Pass |
| `D` | Double (API sends `"D"`, **not** `"X"`) |
| `R` | Redouble |
| `{suit}{level}` | Bid — e.g. `H2` = 2♥, `N3` = 3NT, `S4` = 4♠ |

---

## 6. Multi-Match Mini-Session Handling

A single miniSessionId for a Swiss Teams round covers multiple simultaneous matches
(e.g. 16 teams → 8 matches). The `registrations` API returns all teams but gives no
match pairings.

### Discovery algorithm

For each registered team ID, probe `watch/{mid}/{regId}/{firstBoard}`:

1. If the team is the NS team for a match, the watch stream is non-empty and the FULL
   event contains `tmDto` with both teams' registration IDs and short names.
2. If the team is the EW team for that match, the watch stream is **empty** (`[]`).
3. Deduplication: use `(min(h_id, v_id), max(h_id, v_id))` as a canonical pair key to
   avoid recording the same match twice.

This loop runs once per mini-session and produces a list of match dicts:
```python
{"ns_reg_id": int, "ew_reg_id": int, "team1": str, "team2": str}
```

### Table ID assignment (TEAM)

After fetching all board plays for a session, plays are grouped by
`(board_number, match_key)`. Within each group, plays are sorted by `ns_reg_id` and
assigned `table_id = "o"` (first) and `"c"` (second).

---

## 7. Name Cleaning

Both registration names and team short names are cleaned via `_clean()` / `clean_name()`:

1. Replace `&nbsp;` (HTML entity) and `\u00a0` (non-breaking space) with regular space.
2. NFKD normalize + ASCII encode: strips diacritics/accents
   (`unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode("ascii")`).

Separators in composed names use `|` (not `—` or `/`) to avoid UTF-8/cp1252 mojibake
on Windows consoles.

---

## 8. Output Formats

### CSV (one row per board-at-table)

Columns: `EventName`, `MatchName`, `EventLocation`, `MatchDate`, `ScoringForm`,
`FilePath`, `DealNum`, `Dealer`, `Vulnerability`, `Hands`, `DDS`, `TableID`,
`North`, `East`, `South`, `West`, `Lead`, `Contract`, `Declarer`, `TricksMade`,
`RawScoreNS`, `Auction`, `Play`, `BiddingMD`, `Commentary`, `NSScore`, `EWScore`

Key mappings:
- `Hands` — `"S:AKJ.QT.9.KJ K932.AT.AQ7.CT Q65.3.KJ82.Q6"` (S, W, N — E inferred)
- `Auction` — dash-separated bids: `"1C-P-1H-X-P-3N-P-P-P"`
- `Play` — underscore-separated card codes: `"S4_S8_SK_S6_..."`
- `NSScore` / `EWScore` — IMPs or MPs (net score); `EWScore = -NSScore`
- `RawScoreNS` — bridge point score (e.g. +140, -100)
- `DDS` — blank (double-dummy analysis not computed)
- `TricksMade` — declarer tricks (from `END_GAME.trick` or derived from result string)

### LIN (BBO format)

Multi-board BBO LIN file. One file per mini-session.

**TEAM structure** (one `vg|` block per match):
```
vg|EventName,MatchName,I,firstBoard,lastBoard,team1,0,team2,0|
rs|o1_result,c1_result,o2_result,...|
pn|S_open,W_open,N_open,E_open,S_closed,W_closed,...|
pg||
qx|o1|st||md|{dealer_code}{S_hand},{W_hand},{N_hand},|sv|{vul}|mb|...|pg||pc|...|pg||mc|{n}|pg||
qx|c1|...
```

**PAIR structure** (single `vg|` block):
```
vg|EventName,MatchName,M,firstBoard,lastBoard|
rs|score1,score2,...|
qx|1|st||md|...|sv|...|mb|...|pg||pc|...|pg||mc|{n}|pg||
qx|1|...  ← second table same board
qx|2|...
```

LIN encoding details:
- `md|` dealer code: `1`=S, `2`=W, `3`=N, `4`=E
- `md|` hand order: S hand, W hand, N hand (E inferred)
- `sv|` vulnerability: `z`=none, `n`=NS, `e`=EW, `b`=both
- `mb|` bids: `p`=pass, `d`=dbl, `r`=rdbl, `1C`/`2H`/`3N` etc.
- `pc|` cards: `S4`=4♠, `HJ`=J♥, etc.
- `mc|{n}` = claim for n total NS tricks; `pg||` after each trick
- `rs|` scores: one entry per table in board order (`o`/`c` for TEAM, index for PAIR)

### PBN (Portable Bridge Notation 2.1)

Multi-board PBN file. One file per mini-session. Records separated by blank lines.

Required tags per record: `[Event]`, `[Site]`, `[Date]`, `[Board]`, `[West]`,
`[North]`, `[East]`, `[South]`, `[Dealer]`, `[Vulnerable]`, `[Deal]`,
`[Declarer]`, `[Contract]`, `[Result]`, `[Score]`

TEAM-only tags: `[HomeTeam]`, `[VisitTeam]`, `[Room]` (`"Open"` / `"Closed"`),
`[Table]`, `[Section]`

Repeat-value shorthand: `"#"` means "same as previous record" for tags that repeat
within the same match (`[Event]`, `[HomeTeam]`, `[VisitTeam]`, `[Section]`).

Auction format: 4 columns (W/N/E/S from dealer), padded with `-` for pre-dealer seats.

Play format: N/E/S/W columns; `*` if claimed; blank line terminator.

---

## 9. Script Responsibilities

| Script | Input | Output | Purpose |
|--------|-------|--------|---------|
| `lovebridge_board.py` | Single replay URL | `board.txt`, `board.pbn`, `board.lin` | Detailed human-readable view of one board (all tables shown) |
| `lovebridge_crawl.py` | — | `lovebridge_deals.csv` | Flat index of every deal in the archive with session metadata and optional per-table contract/result |
| `lovebridge_event.py` | Session URL or `--archive`/`--recent` | `output/{mid}.lin`, `output/{mid}.pbn`, `lovebridge_full.csv` | Full auction/play export; one LIN+PBN per session, one combined CSV for all |

### lovebridge_board.py

Shared library and standalone script. Exports constants, HTTP helpers, card/bid
formatters, and the `fetch_board` / `fetch_watch` / `fetch_pair_frequencies` /
`fetch_team_frequencies` functions used by the other scripts.

### lovebridge_crawl.py

Parallel crawl of all archived sessions. Uses `ThreadPoolExecutor` (default 5 workers).
Per-table mode (`--per-table`) adds frequency API calls per board:
- **PAIR sessions**: `pair-frequencies` — one call per board; gives per-table contract/result
- **TEAM sessions**: `team-frequencies` — one call per board; gives open+closed room
  results including leads (available even when `replay=False`)

### lovebridge_event.py

Fetches full auction and play data for export to LIN/PBN/CSV.

**Output layout** (controlled by `--out`, default `output/`):
```
{out}/archive/{mid}.csv/.lin/.pbn   — archived sessions
{out}/recent/{mid}.csv/.lin/.pbn    — closed (recent) sessions
{out}/lovebridge_full.csv           — combined rows from all sessions
```

**Input modes**:
- Single URL: `py lovebridge_event.py "<url>"`
- `--archive`: fetch all `status == "ARCHIVED"` sessions from the REST API
- `--recent`: fetch all `status == "CLOSED"` sessions from the WebSocket STOMP feed
- (neither flag): run both `--archive` and `--recent`

**Single-session flow** (`_export_session`):
1. Resolve URL → `miniSessionId` + session metadata
2. Fetch board list and registrations
3. For PAIR: `fetch_all_pair_plays()` — pair-frequencies + concurrent watch calls
4. For TEAM: `fetch_all_team_plays()` — match discovery + concurrent watch calls per match,
   then supplement missing leads from `team-frequencies`
5. Build CSV rows (`build_csv_rows`), LIN (`build_lin`), PBN (`build_pbn`)
6. Write files

**Bulk-export flow** (`export_all` with `--archive`/`--recent`):
- Iterates sessions sequentially; `--skip-existing` skips where `{out}/*.lin` already exists
- Accumulates all CSV rows in memory; writes one `lovebridge_full.csv` at the end

---

## 10. Key Implementation Notes

- **`END_GAME.trick` = declarer tricks**: The API field is misleadingly named. It always
  holds the number of tricks won by the declaring side, regardless of direction. Never apply
  `13 - trick` for EW declarers — that was a past bug, now fixed.
- **Bid code `"D"` = Double**: The API sends `"D"` for Double in the `bg` array, not `"X"`.
  Both `parse_bid()` and `_get_doubled()` handle `"X"` as an alias for backwards compatibility.
- **`"ALL"` vulnerability**: `board.vulnerability` returns `"ALL"` (not `"BOTH"`) for
  both-vulnerable boards. All mapping dicts include `"ALL"` as an alias for `"BOTH"`.
- **`tr` fallback for play data**: When `PLAY_CARD` events are absent (`replay=False`),
  the `FULL` event's `tr` field may contain a compact trick sequence. `_lead_from_tr()` and
  `_play_from_tr()` extract lead and play sequence from it.
- **Lead fallback from `team-frequencies`**: For TEAM sessions where the watch stream has
  no play data but `team-frequencies` has a lead, `fetch_all_team_plays()` supplements
  the `lead` field post-hoc.
- **Contract cross-validation**: `_parse_board_play()` cross-checks the contract derived
  from `END_AUCTION` against what is derivable from the `bg` bid list. Mismatches are
  printed to stderr as warnings.
- **NS-only watch data**: For TEAM events, only the NS team's watch stream for a board
  is non-empty. The EW team's ID returns `[]`. This is why match discovery must probe
  every registration ID.
- **`&nbsp;` in names**: Registration names from the API often contain literal `&nbsp;`
  HTML entities. These must be stripped before display or comparison.
- **Windows console encoding**: Unicode suit symbols (♠♥♦♣) and non-ASCII characters
  cause `cp1252` encode errors on the Windows console. Write via
  `sys.stdout.buffer.write(text.encode(sys.stdout.encoding, errors="replace"))`.
- **UTF-8 / cp1252 mojibake**: Writing `—` (U+2014, em dash) to a cp1252 console
  produces `â€"`. Avoided by using only ASCII separators (`|`) in composed names.
- **`find_mini_session_id`**: Returns the **first** matching mini-session for a given
  `(serverId, segmentId)` pair. For segments with multiple mini-sessions this may not
  be the intended one — use the full session URL (`/screen/{miniSessionId}`) when
  precision is required.
