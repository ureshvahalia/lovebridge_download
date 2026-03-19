#!/usr/bin/env python
"""
LoveBridge Board Extractor
===========================
Fetches all available information for one board replay and writes it to a
human-readable text file, a PBN file, and a LIN file.

The input is a replay URL of the form produced by lovebridge_crawl.py --per-table:
  https://vugraph.lovebridge.com/screen/{serverId}/{segmentId}
    ?screen=replay&ns={nsRegistrationId}&board={boardNumber}&round={roundNumber}

Usage:
  py lovebridge_board.py "<replay_url>" [--output board.txt]

Example:
  py lovebridge_board.py "https://vugraph.lovebridge.com/screen/hkcba/132898?screen=replay&ns=132826&board=1&round=1"

Output files (derived from --output):
  board.txt   – human-readable text
  board.pbn   – Portable Bridge Notation (PBN 2.1)
  board.lin   – BBO LIN format
"""

import os
import requests
import sys
import argparse
from urllib.parse import urlparse, parse_qs

BASE_URL = "https://vugraph.lovebridge.com"

SUIT_SYMBOL  = {"S": "\u2660", "H": "\u2665", "D": "\u2666", "C": "\u2663", "N": "NT"}
SUIT_NAME    = {"S": "Spades", "H": "Hearts", "D": "Diamonds", "C": "Clubs", "N": "No Trump"}
RANK_DISPLAY = {2:"2",3:"3",4:"4",5:"5",6:"6",7:"7",8:"8",9:"9",
                10:"T",11:"J",12:"Q",13:"K",14:"A"}
DIR_NAME     = {"N": "North", "E": "East", "S": "South", "W": "West"}
VUL_DISPLAY  = {
    "NONE":        "None",
    "NORTH_SOUTH": "N-S",
    "EAST_WEST":   "E-W",
    "BOTH":        "Both",
    "ALL":         "Both",
}
CLOCKWISE = {"N": "E", "E": "S", "S": "W", "W": "N"}

# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------

def make_http() -> requests.Session:
    s = requests.Session()
    s.headers.update({
        "Accept": "application/json",
        "User-Agent": "Mozilla/5.0 (compatible; LoveBridgeBoardExtractor/1.0)",
    })
    return s

def get_json(http: requests.Session, url: str) -> list | dict | None:
    r = http.get(url, timeout=30)
    r.raise_for_status()
    text = r.text.strip()
    if not text or text.startswith("<!"):
        return None
    return r.json()

# ---------------------------------------------------------------------------
# URL parsing
# ---------------------------------------------------------------------------

def parse_replay_url(url: str) -> tuple[str, int, int, int, int]:
    """Return (serverId, segmentId, ns, board, round) from a replay URL."""
    parsed = urlparse(url)
    # path: /screen/{serverId}/{segmentId}
    parts = parsed.path.strip("/").split("/")
    if len(parts) < 3 or parts[0] != "screen":
        raise ValueError(f"Unexpected URL path: {parsed.path!r}")
    server_id  = parts[1]
    segment_id = int(parts[2])
    qs = parse_qs(parsed.query)
    ns     = int(qs["ns"][0])
    board  = int(qs["board"][0])
    round_ = int(qs.get("round", ["1"])[0])
    return server_id, segment_id, ns, board, round_

# ---------------------------------------------------------------------------
# API helpers
# ---------------------------------------------------------------------------

def find_mini_session_id(http: requests.Session, server_id: str, segment_id: int) -> tuple[str, dict]:
    """Look up the miniSessionId for a given serverId + segmentId."""
    data = get_json(http, f"{BASE_URL}/api/archive/miniSessions")
    if not isinstance(data, list):
        raise ValueError(f"Unexpected response for miniSessions: {type(data)}")
    for s in data:
        if s.get("serverId") == server_id and s.get("segmentId") == segment_id:
            return s["miniSessionId"], s
    raise ValueError(f"No miniSession found for {server_id}/{segment_id}")

def fetch_board(http: requests.Session, mini_session_id: str, board_number: int) -> dict:
    data = get_json(http, f"{BASE_URL}/api/archive/board/{mini_session_id}/{board_number}")
    if not isinstance(data, dict):
        raise ValueError(f"Unexpected board response for {mini_session_id}/{board_number}")
    return data

def fetch_watch(http: requests.Session, mini_session_id: str, ns: int, board_number: int) -> list[dict]:
    data = get_json(http, f"{BASE_URL}/api/archive/watch/{mini_session_id}/{ns}/{board_number}")
    return data if isinstance(data, list) else []

def fetch_pair_frequencies(http: requests.Session, mini_session_id: str, board_number: int) -> list[dict]:
    data = get_json(http, f"{BASE_URL}/api/archive/pair-frequencies/{mini_session_id}/{board_number}")
    return data if isinstance(data, list) else []

def fetch_team_frequencies(http: requests.Session, mini_session_id: str, board_number: int) -> list[dict]:
    """Per-match results for TEAM sessions (open + closed room per entry).

    Each entry's openResult/closedResult includes a 'lead' field even when
    replay=False (i.e. the full card-by-card play was not recorded).
    HOME reg plays NS in the open room; VISITING reg plays NS in the closed room.
    Returns [] for PAIR sessions.
    """
    data = get_json(http, f"{BASE_URL}/api/archive/team-frequencies/{mini_session_id}/{board_number}")
    return data if isinstance(data, list) else []

# ---------------------------------------------------------------------------
# Card / bid formatting
# ---------------------------------------------------------------------------

def parse_card(code: str) -> tuple[str, str, int]:
    """Parse a card code like 'EC14' → ('E', 'C', 14)."""
    direction = code[0]
    suit      = code[1]
    rank      = int(code[2:])
    return direction, suit, rank

def card_display(suit: str, rank: int) -> str:
    return SUIT_SYMBOL[suit] + RANK_DISPLAY[rank]

def parse_bid(bv: str) -> str:
    """Convert internal bid code to display string. e.g. 'S4' → '4♠', 'P' → 'Pass'."""
    if bv == "P":           return "Pass"
    if bv in ("X", "D"):   return "Dbl"   # API uses "D" for Double
    if bv == "R":           return "Rdbl"
    suit  = bv[0]   # S/H/D/C/N
    level = bv[1:]
    return level + SUIT_SYMBOL[suit]

def _get_doubled(bg: list[dict]) -> str:
    """Derive doubled status from auction bids: '' / 'X' / 'XX'."""
    status = ""
    for call in bg:
        bv = call.get("bv", "")
        if bv == "P":
            continue
        elif bv in ("X", "D"):   # API uses "D" for Double
            status = "X"
        elif bv == "R":
            status = "XX"
        else:
            status = ""          # any level bid resets
    return status

def _derive_contract_from_bg(bg: list[dict]) -> tuple[str, str, str, bool]:
    """
    Derive (level, suit, declarer_dir, passed_out) from the raw auction bid list.
    passed_out=True when no level bid was found (all four players passed).
    Declarer = first player of the declaring side to have bid the trump suit.
    """
    final_bid = None
    for call in bg:
        bv = call.get("bv", "")
        if bv not in ("P", "X", "D", "R") and len(bv) >= 2:
            final_bid = call

    if final_bid is None:
        return "", "", "", True   # passed out

    suit      = final_bid["bv"][0]    # S/H/D/C/N
    level     = final_bid["bv"][1:]
    final_dir = final_bid["d"]
    declaring_side = {"N", "S"} if final_dir in ("N", "S") else {"E", "W"}

    # Declarer = first player of the declaring side to have bid the trump suit
    declarer = ""
    for call in bg:
        bv = call.get("bv", "")
        d  = call.get("d", "")
        if d in declaring_side and len(bv) >= 2 and bv[0] == suit:
            declarer = d
            break

    return level, suit, declarer or final_dir, False

def format_suit_holding(holding: str, suit: str) -> str:
    """Format one suit's holding: '♠ KJ942' or '♠ -' if void."""
    if not holding or holding == "-":
        return f"{SUIT_SYMBOL[suit]} -"
    return f"{SUIT_SYMBOL[suit]} {holding}"

# ---------------------------------------------------------------------------
# Diagram: north-at-top compass layout
# ---------------------------------------------------------------------------

def format_diagram(hands: dict[str, list[str]]) -> list[str]:
    """
    Return lines for a 4-hand diagram.
    hands keys: 'N', 'E', 'S', 'W'
    Each value is a list [spades, hearts, diamonds, clubs].
    """
    suits = ["S", "H", "D", "C"]
    col_w = 22  # width of each side panel

    lines = []

    # North
    for suit, holding in zip(suits, hands["N"]):
        lines.append(" " * 14 + format_suit_holding(holding, suit))

    lines.append("")

    # West + East (side by side)
    west_lines = [format_suit_holding(h, s) for s, h in zip(suits, hands["W"])]
    east_lines = [format_suit_holding(h, s) for s, h in zip(suits, hands["E"])]
    for w, e in zip(west_lines, east_lines):
        lines.append(f"{w:<{col_w}}      {e}")

    lines.append("")

    # South
    for suit, holding in zip(suits, hands["S"]):
        lines.append(" " * 14 + format_suit_holding(holding, suit))

    return lines

# ---------------------------------------------------------------------------
# Auction formatting (text)
# ---------------------------------------------------------------------------

def format_auction(bg: list[dict], dealer: str) -> list[str]:
    """
    Format the auction as a 4-column table starting from dealer.
    Collect footnotes for alerted bids.
    """
    cols  = ["W", "N", "E", "S"]
    col_w = 10
    start = cols.index(dealer)
    order = cols[start:] + cols[:start]

    header = "".join(f"{DIR_NAME[d]:<{col_w}}" for d in order)

    footnotes_clean = []
    fn_counter      = 0
    annotated       = []

    for call in bg:
        bid_str = parse_bid(call["bv"])
        expl    = call.get("expl", {})
        alerted = call.get("al") == "t"
        if alerted or expl:
            fn_counter += 1
            marker = f"({fn_counter})"
            expl_text = next(iter(expl.values()), "") if isinstance(expl, dict) else ""
            footnotes_clean.append(f"  {marker} {expl_text}" if expl_text else f"  {marker} [alerted]")
            bid_str += marker
        annotated.append((call["d"], bid_str))

    # Lay out into 4-column grid
    grid    = []
    cur_row = [""] * 4
    col_ptr = 0
    for direction, bid_str in annotated:
        col = order.index(direction)
        cur_row[col] = bid_str
        col_ptr += 1
        if col_ptr == 4:
            grid.append(cur_row[:])
            cur_row  = [""] * 4
            col_ptr  = 0
    if any(cur_row):
        grid.append(cur_row)

    lines = [header, "-" * (col_w * 4)]
    for r in grid:
        lines.append("".join(f"{cell:<{col_w}}" for cell in r))
    if footnotes_clean:
        lines.append("")
        lines.extend(footnotes_clean)
    return lines

# ---------------------------------------------------------------------------
# Play formatting (text)
# ---------------------------------------------------------------------------

def format_play(events: list[dict]) -> tuple[list[str], int, int]:
    """
    Build trick-by-trick play from PLAY_CARD / END_TRICK / CLAIM events.
    Falls back to the 'tr' array in the FULL event when no PLAY_CARD events
    are present (e.g. replay=False tables in closed/recent sessions).
    Returns (lines, ns_tricks, ew_tricks).
    """
    lines        = []
    trick_num    = 0
    pending      = []   # cards in current trick
    leader       = None
    ns_tricks    = 0
    ew_tricks    = 0

    has_play_cards = any(e["tt"] == "PLAY_CARD" for e in events)

    if has_play_cards:
        for evt in events:
            tt = evt["tt"]
            p  = evt.get("payload", {})

            if tt == "PLAY_CARD":
                card_code = p["c"]
                d, suit, rank = parse_card(card_code)
                if not pending:
                    leader = d
                pending.append((d, suit, rank))
            elif tt == "END_TRICK":
                trick_num += 1
                winner = p["wd"]
                ordered = []
                assert leader is not None  # END_TRICK always follows ≥1 PLAY_CARD
                cur_dir = leader
                for _ in range(4):
                    card = next((c for c in pending if c[0] == cur_dir), None)
                    if card:
                        ordered.append(card_display(card[1], card[2]))
                    cur_dir = CLOCKWISE[cur_dir]

                if winner in ("N", "S"):
                    ns_tricks += 1
                else:
                    ew_tricks += 1

                cards_str = "  ".join(f"{c:<4}" for c in ordered)
                lines.append(
                    f"  Trick {trick_num:>2} ({leader}): {cards_str}  → {DIR_NAME[winner]}"
                )
                pending = []
                leader  = winner

            elif tt == "CLAIM":
                claim_tricks = p.get("tcount")
                claimer      = p.get("dir")
                expl         = p.get("expl", "")
                if pending:
                    trick_num += 1
                    ordered = []
                    assert leader is not None
                    cur_dir = leader
                    for _ in range(4):
                        card = next((c for c in pending if c[0] == cur_dir), None)
                        if card:
                            ordered.append(card_display(card[1], card[2]))
                        cur_dir = CLOCKWISE[cur_dir]
                    cards_str = "  ".join(f"{c:<4}" for c in ordered)
                    lines.append(
                        f"  Trick {trick_num:>2} ({leader}): {cards_str}  [incomplete — claim by {DIR_NAME[claimer]}]"
                    )
                    pending = []
                claim_msg = f"  Claim by {DIR_NAME[claimer]}: {claim_tricks} total tricks for NS"
                if expl:
                    claim_msg += f" ({expl})"
                lines.append(claim_msg)
    else:
        # Fallback: parse tr from FULL event
        full_payload = next((e["payload"] for e in events if e["tt"] == "FULL"), {})
        for trick_str in (full_payload.get("tr") or []):
            parts = trick_str.split(",")
            if len(parts) < 2:
                continue
            trick_num  += 1
            trick_leader = parts[0]
            is_complete  = len(parts[-1]) == 1
            card_parts   = parts[1:-1] if is_complete else parts[1:]
            winner       = parts[-1] if is_complete else None
            ordered = []
            cur_dir = trick_leader
            for _ in range(4):
                code = next((c for c in card_parts if c.startswith(cur_dir)), None)
                if code:
                    try:
                        _, suit, rank = parse_card(code)
                        ordered.append(card_display(suit, rank))
                    except Exception:
                        pass
                cur_dir = CLOCKWISE[cur_dir]
            cards_str = "  ".join(f"{c:<4}" for c in ordered)
            if winner:
                if winner in ("N", "S"):
                    ns_tricks += 1
                else:
                    ew_tricks += 1
                lines.append(
                    f"  Trick {trick_num:>2} ({trick_leader}): {cards_str}  → {DIR_NAME[winner]}"
                )
            else:
                lines.append(
                    f"  Trick {trick_num:>2} ({trick_leader}): {cards_str}  [incomplete]"
                )

    return lines, ns_tricks, ew_tricks

# ---------------------------------------------------------------------------
# Double-dummy table (text)
# ---------------------------------------------------------------------------

def format_dds(optimum: dict) -> list[str]:
    """Format the double-dummy analysis table."""
    max_tricks = optimum.get("maxTricks", {})
    par_score  = optimum.get("score")
    suits = ["NT", "SPADE", "HEART", "DIAMOND", "CLUB"]
    suit_syms = ["NT", "\u2660", "\u2665", "\u2666", "\u2663"]

    header = f"  {'':12}" + "".join(f"{s:>5}" for s in suit_syms)
    lines  = [header, "  " + "-" * (12 + 5 * 5)]

    for pair, dirs in [("N/S", ["NORTH", "SOUTH"]), ("E/W", ["EAST", "WEST"])]:
        row_vals = []
        for suit in suits:
            tricks = max(max_tricks.get(d, {}).get(suit, 0) for d in dirs)
            row_vals.append(tricks)
        lines.append(f"  {pair + ':':<12}" + "".join(f"{v:>5}" for v in row_vals))

    if par_score is not None:
        sign = "+" if par_score > 0 else ""
        lines.append(f"\n  Par score: {sign}{par_score}")
    return lines

# ---------------------------------------------------------------------------
# Score comparison table (text)
# ---------------------------------------------------------------------------

def format_freq_table(freqs: list[dict], ns_id: int, reg_names: dict[int, str]) -> list[str]:
    if not freqs:
        return ["  (no frequency data available)"]

    lines = [f"  {'NS Pair':<30}  {'EW Pair':<30}  {'Contract':<10}  {'Lead':<5}  {'Result':>7}  {'NS Sc':>7}  {'NS Pts':>8}"]
    lines.append("  " + "-" * 100)

    for f in freqs:
        regs     = f.get("registrations", {})
        ns       = regs.get("N-S")
        ew       = regs.get("E-W")
        ns_name  = reg_names.get(ns, str(ns))[:29]
        ew_name  = reg_names.get(ew, str(ew))[:29]
        contract = f.get("contract", "")
        lead     = f.get("lead", "")
        result   = f.get("result", "")
        ns_score = f.get("scores", {}).get("N-S", "")
        ns_pts   = f.get("points", {}).get("N-S", "")

        marker = " ◄" if ns == ns_id else ""
        result_str = (f"+{result}" if isinstance(result, int) and result > 0
                      else str(result) if result != "" else "")
        lines.append(
            f"  {ns_name:<30}  {ew_name:<30}  {contract:<10}  {lead:<5}  {result_str:>7}  {str(ns_score):>7}  {str(round(ns_pts,2)) if isinstance(ns_pts,float) else str(ns_pts):>8}{marker}"
        )
    return lines

# ---------------------------------------------------------------------------
# Play extraction (structured, for PBN / LIN)
# ---------------------------------------------------------------------------

def extract_tricks(events: list[dict]) -> tuple[list[dict], dict | None]:
    """
    Parse PLAY_CARD / END_TRICK / CLAIM events into structured trick records.
    Falls back to the 'tr' array embedded in the FULL event when no PLAY_CARD
    events are present (e.g. replay=False tables in recent/closed sessions).

    Returns:
      tricks – list of {leader, cards: {dir: (suit, rank)}, winner (None if incomplete)}
      claim  – {claimer, total_ns_tricks} or None
    """
    tricks        = []
    pending_cards = {}   # dir -> (suit, rank)
    leader        = None
    claim         = None

    for evt in events:
        tt = evt["tt"]
        p  = evt.get("payload", {})

        if tt == "PLAY_CARD":
            d, suit, rank = parse_card(p["c"])
            if not pending_cards:
                leader = d
            pending_cards[d] = (suit, rank)

        elif tt == "END_TRICK":
            winner = p["wd"]
            tricks.append({
                "leader": leader,
                "cards":  dict(pending_cards),
                "winner": winner,
            })
            pending_cards = {}
            leader = winner

        elif tt == "CLAIM":
            claim = {
                "claimer":         p.get("dir"),
                "total_ns_tricks": p.get("tcount"),
                "expl":            p.get("expl", ""),
            }
            if pending_cards:
                tricks.append({
                    "leader": leader,
                    "cards":  dict(pending_cards),
                    "winner": None,   # incomplete trick
                })
            pending_cards = {}

    # Fallback: if no PLAY_CARD/END_TRICK events were found, parse the 'tr'
    # trick sequence embedded in the FULL event payload.  Each entry has the
    # form '{leader},{dir}{suit}{rank},…,{winner}' (complete trick) or
    # '{leader},{dir}{suit}{rank},…' with no trailing 1-char winner (incomplete).
    if not tricks:
        full_payload = next(
            (e["payload"] for e in events if e["tt"] == "FULL"), {}
        )
        for trick_str in (full_payload.get("tr") or []):
            parts = trick_str.split(",")
            if len(parts) < 2:
                continue
            trick_leader = parts[0]
            is_complete  = len(parts[-1]) == 1   # last element is a direction char
            card_parts   = parts[1:-1] if is_complete else parts[1:]
            winner       = parts[-1] if is_complete else None
            cards: dict[str, tuple[str, int]] = {}
            for code in card_parts:
                try:
                    d, suit, rank = parse_card(code)
                    cards[d] = (suit, rank)
                except Exception:
                    pass
            tricks.append({"leader": trick_leader, "cards": cards, "winner": winner})

    return tricks, claim

# ---------------------------------------------------------------------------
# Data fetching
# ---------------------------------------------------------------------------

def fetch_board_data(url: str, http: requests.Session) -> dict:
    """Fetch and parse all data for a replay URL. Returns a data dict."""
    server_id, segment_id, ns, board_number, round_num = parse_replay_url(url)

    print(f"Looking up session {server_id}/{segment_id} …", file=sys.stderr)
    mini_session_id, session = find_mini_session_id(http, server_id, segment_id)
    print(f"  miniSessionId: {mini_session_id}", file=sys.stderr)
    print(f"Fetching board {board_number} data …", file=sys.stderr)

    board_data    = fetch_board(http, mini_session_id, board_number)
    events        = fetch_watch(http, mini_session_id, ns, board_number)
    freqs         = fetch_pair_frequencies(http, mini_session_id, board_number)
    registrations = get_json(http, f"{BASE_URL}/api/archive/registrations/{mini_session_id}") or []

    if not events:
        raise ValueError(f"No replay data for {mini_session_id}/ns={ns}/board={board_number}")

    full     = next((e["payload"] for e in events if e["tt"] == "FULL"),        {})
    end_game = next((e["payload"] for e in events if e["tt"] == "END_GAME"),    {})
    end_auc  = next((e["payload"] for e in events if e["tt"] == "END_AUCTION"), {})

    ps       = full.get("ps", {})
    pairs    = full.get("pairs", {})
    regs_ids = full.get("regs", {})
    bg       = full.get("bg", [])

    def clean(name: str) -> str:
        return name.replace("&nbsp;", " ").replace("\u00a0", " ")

    reg_names: dict[int, str] = {
        r["registrationId"]: clean(r.get("name", ""))
        for r in registrations
        if "registrationId" in r
    }
    reg_names.setdefault(regs_ids.get("N"), pairs.get("N", ""))
    reg_names.setdefault(regs_ids.get("E"), pairs.get("E", ""))

    board_hands_raw = board_data.get("hands", {})
    dir_map = {"NORTH": "N", "EAST": "E", "SOUTH": "S", "WEST": "W"}
    hands = {
        short: board_hands_raw.get(long, ["", "", "", ""])
        for long, short in dir_map.items()
    }

    dealer        = board_data.get("dealer", full.get("d", "?"))
    vulnerability = board_data.get("vulnerability", "?")
    optimum       = board_data.get("optimumScores", {})

    if end_auc:
        contract_suit   = end_auc.get("suit", "")
        contract_level  = end_auc.get("level", "")
        declarer_dir    = end_auc.get("dec", "")
        passed_out      = end_auc.get("pass", "f") == "t"
        contract_mod    = end_auc.get("mod", "")   # "D"=doubled, "R"=redoubled, ""=undoubled
    else:
        contract_suit = contract_level = declarer_dir = contract_mod = ""
        passed_out = False

    # Cross-validate: full contract from END_AUCTION vs. derived from bg auction
    if end_auc:
        bg_level, bg_suit, bg_dec, bg_passed = _derive_contract_from_bg(bg)
        _MOD_TO_DBL = {"D": "X", "R": "XX"}
        mismatches = []
        if passed_out:
            if not bg_passed:
                mismatches.append(
                    f"passed_out: END_AUCTION says yes but bg has contract {bg_level}{bg_suit}"
                )
        elif bg_passed:
            mismatches.append(
                f"passed_out: bg says yes but END_AUCTION has {contract_level}{contract_suit} by {declarer_dir}"
            )
        else:
            if str(contract_level) != bg_level:
                mismatches.append(f"level: END_AUCTION={contract_level!r} bg={bg_level!r}")
            if contract_suit != bg_suit:
                mismatches.append(f"suit: END_AUCTION={contract_suit!r} bg={bg_suit!r}")
            if declarer_dir != bg_dec:
                mismatches.append(f"declarer: END_AUCTION={declarer_dir!r} bg={bg_dec!r}")
            doubled_from_mod = _MOD_TO_DBL.get(contract_mod, "")
            doubled_from_bg  = _get_doubled(bg)
            if doubled_from_mod != doubled_from_bg:
                mismatches.append(
                    f"doubled: END_AUCTION.mod={contract_mod!r} → {doubled_from_mod!r} bg={doubled_from_bg!r}"
                )
        if mismatches:
            print(
                f"  WARNING board {board_number}: contract mismatch — "
                + "; ".join(mismatches),
                file=sys.stderr,
            )

    dec_tricks = end_game.get("trick")
    score_val = end_game.get("value")
    unit_val  = end_game.get("uval")
    unit_str  = (end_game.get("unit") or "").strip()

    first_play_code = next(
        (e["payload"]["c"] for e in events if e["tt"] == "PLAY_CARD"), None
    )
    # Fallback: if no PLAY_CARD events, get opening lead from FULL.tr
    if not first_play_code:
        _full_tr = (full.get("tr") or [])
        if _full_tr:
            _parts = _full_tr[0].split(",")
            if len(_parts) >= 2:
                first_play_code = _parts[1]

    return {
        "url":              url,
        "server_id":        server_id,
        "segment_id":       segment_id,
        "ns":               ns,
        "board_number":     board_number,
        "round_num":        round_num,
        "mini_session_id":  mini_session_id,
        "session":          session,
        "board_data":       board_data,
        "events":           events,
        "freqs":            freqs,
        "reg_names":        reg_names,
        "hands":            hands,
        "ps":               ps,
        "pairs":            pairs,
        "regs_ids":         regs_ids,
        "bg":               bg,
        "dealer":           dealer,
        "vulnerability":    vulnerability,
        "optimum":          optimum,
        "contract_suit":    contract_suit,
        "contract_level":   contract_level,
        "contract_mod":     contract_mod,
        "declarer_dir":     declarer_dir,
        "passed_out":       passed_out,
        "dec_tricks":       dec_tricks,
        "score_val":        score_val,
        "unit_val":         unit_val,
        "unit_str":         unit_str,
        "first_play_code":  first_play_code,
    }

# ---------------------------------------------------------------------------
# Text formatter
# ---------------------------------------------------------------------------

def format_txt(data: dict) -> str:
    url           = data["url"]
    session       = data["session"]
    board_number  = data["board_number"]
    round_num     = data["round_num"]
    ns            = data["ns"]
    hands         = data["hands"]
    ps            = data["ps"]
    pairs         = data["pairs"]
    bg            = data["bg"]
    dealer        = data["dealer"]
    vulnerability = data["vulnerability"]
    optimum       = data["optimum"]
    contract_suit  = data["contract_suit"]
    contract_level = data["contract_level"]
    contract_mod   = data["contract_mod"]
    declarer_dir   = data["declarer_dir"]
    passed_out     = data["passed_out"]
    dec_tricks     = data["dec_tricks"]
    score_val      = data["score_val"]
    unit_val       = data["unit_val"]
    unit_str       = data["unit_str"]
    freqs          = data["freqs"]
    reg_names      = data["reg_names"]
    events         = data["events"]

    dealer_short = dealer[0] if dealer else "?"

    # Contract details
    if contract_level and not passed_out:
        tricks_needed = 6 + int(contract_level)
        overtricks    = (dec_tricks - tricks_needed) if dec_tricks is not None else None
    else:
        overtricks = None

    # Opening lead
    first_play = data["first_play_code"]
    if first_play:
        ld, ls, lr = parse_card(first_play)
        opening_lead = f"{card_display(ls, lr)} ({DIR_NAME[ld]})"
    else:
        opening_lead = "—"

    play_lines, _, _ = format_play(events)

    lines = []
    sep   = "=" * 72

    def section(title: str):
        lines.append("")
        lines.append(title)
        lines.append("-" * len(title))

    lines.append(sep)
    lines.append("LOVEBRIDGE BOARD REPLAY")
    lines.append(sep)
    lines.append(f"URL: {url}")

    section("SESSION")
    lines.append(f"  Tournament:    {session.get('tournamentName', '')}")
    lines.append(f"  Event:         {session.get('eventName', '')}")
    lines.append(f"  Segment:       {session.get('segmentName', '')}")
    lines.append(f"  Location:      {session.get('location', '')}   Date: {(session.get('startDateTime') or '')[:10]}")
    lines.append(f"  Session:       {session.get('session', '')}   Round: {round_num}")
    lines.append(f"  Format:        {session.get('type', '')} / {session.get('calcType', '')} / {session.get('arrangeType', '')}")

    section("BOARD")
    lines.append(f"  Board:         {board_number}")
    lines.append(f"  Dealer:        {DIR_NAME.get(dealer_short, dealer)}")
    lines.append(f"  Vulnerability: {VUL_DISPLAY.get(vulnerability, vulnerability)}")

    section("PLAYERS")
    for d in ["N", "E", "S", "W"]:
        player_info = ps.get(d, {})
        pair_dir    = "N" if d in ("N", "S") else "E"
        pair_name   = pairs.get(pair_dir, "")
        player_name = player_info.get("name", "?") if player_info else "?"
        lines.append(f"  {DIR_NAME[d]:<6}: {player_name:<20}  [{pair_name}]")

    section("DEAL")
    lines.extend(format_diagram(hands))

    section("AUCTION")
    auction_lines = format_auction(bg, dealer_short)
    lines.extend("  " + l for l in auction_lines)

    section("CONTRACT")
    if passed_out:
        lines.append("  Passed out")
    elif contract_level:
        mod_str = {"D": " Dbl", "R": " Rdbl"}.get(contract_mod, "")
        contract_str = f"{contract_level}{SUIT_SYMBOL.get(contract_suit, contract_suit)}{mod_str}"
        lines.append(f"  {contract_str} by {DIR_NAME.get(declarer_dir, declarer_dir)}")
    lines.append(f"  Opening lead: {opening_lead}")

    section("PLAY")
    lines.extend(play_lines)

    section("RESULT")
    if dec_tricks is not None:
        declarer_ns = declarer_dir in ("N", "S")
        ns_t = dec_tricks if declarer_ns else (13 - dec_tricks)
        ew_t = 13 - ns_t
        lines.append(f"  NS tricks: {ns_t}   EW tricks: {ew_t}")
    if overtricks is not None:
        if overtricks == 0:
            made_str = "Made exactly"
        elif overtricks > 0:
            made_str = f"Made +{overtricks}"
        else:
            made_str = f"Down {abs(overtricks)}"
        lines.append(f"  Outcome:   {made_str}")
    if score_val is not None:
        sign = "+" if score_val > 0 else ""
        ew_score = -score_val
        lines.append(f"  NS score:  {sign}{score_val}   EW score: {'+' if ew_score > 0 else ''}{ew_score}")
    if unit_val is not None and unit_str:
        sign = "+" if unit_val > 0 else ""
        lines.append(f"  NS {unit_str}:   {sign}{unit_val}")

    if optimum:
        section("DOUBLE DUMMY ANALYSIS")
        lines.extend(format_dds(optimum))

    section("ALL TABLES (this board)")
    freq_lines = format_freq_table(freqs, ns, reg_names)
    lines.extend(freq_lines)

    lines.append("")
    lines.append(sep)

    return "\n".join(lines)

# ---------------------------------------------------------------------------
# PBN formatter
# ---------------------------------------------------------------------------

def _pbn_bid(bv: str) -> str:
    """Convert internal bid code to PBN string."""
    if bv == "P":           return "Pass"
    if bv in ("X", "D"):   return "X"   # API uses "D" for Double
    if bv == "R":           return "XX"
    suit_map = {"S": "S", "H": "H", "D": "D", "C": "C", "N": "NT"}
    return bv[1:] + suit_map.get(bv[0], bv[0])   # e.g. "S4" → "4S", "N1" → "1NT"

def _pbn_hand(holding_list: list[str]) -> str:
    """Format [spades, hearts, diamonds, clubs] as 'spades.hearts.diamonds.clubs'."""
    return ".".join(h if h else "" for h in holding_list)

def to_pbn(data: dict) -> str:
    """Generate PBN 2.1 output for the board."""
    session       = data["session"]
    board_number  = data["board_number"]
    hands         = data["hands"]
    ps            = data["ps"]
    bg            = data["bg"]
    dealer        = data["dealer"]
    vulnerability = data["vulnerability"]
    contract_suit  = data["contract_suit"]
    contract_level = data["contract_level"]
    contract_mod   = data["contract_mod"]
    declarer_dir   = data["declarer_dir"]
    passed_out     = data["passed_out"]
    dec_tricks     = data["dec_tricks"]
    score_val      = data["score_val"]
    events         = data["events"]

    dealer_short = dealer[0] if dealer else "N"

    lines = []
    lines.append("% PBN 2.1")
    lines.append("% EXPORT")
    lines.append("%")

    # Event / site / date
    event_str = " - ".join(filter(None, [
        session.get("tournamentName", ""),
        session.get("eventName", ""),
        session.get("segmentName", ""),
    ]))
    lines.append(f'[Event "{event_str}"]')
    lines.append(f'[Site "{session.get("location", "")}"]')
    date_str = (session.get("startDateTime") or "")[:10].replace("-", ".")
    lines.append(f'[Date "{date_str}"]')
    lines.append(f'[Board "{board_number}"]')

    # Player names
    for d in ["W", "N", "E", "S"]:
        player_info = ps.get(d, {})
        name = player_info.get("name", "") if player_info else ""
        lines.append(f'[{DIR_NAME[d]} "{name}"]')

    # Dealer
    lines.append(f'[Dealer "{dealer_short}"]')

    # Vulnerability
    vul_pbn = {"NONE": "None", "NORTH_SOUTH": "NS", "EAST_WEST": "EW", "BOTH": "Both", "ALL": "Both"}
    lines.append(f'[Vulnerable "{vul_pbn.get(vulnerability, "None")}"]')

    # Deal: "first_dir:hand_first hand_next hand_next hand_next" clockwise
    compass = ["N", "E", "S", "W"]
    start = compass.index(dealer_short)
    dir_order = compass[start:] + compass[:start]
    deal_hands = " ".join(_pbn_hand(hands[d]) for d in dir_order)
    lines.append(f'[Deal "{dealer_short}:{deal_hands}"]')

    # Scoring
    lines.append(f'[Scoring "{session.get("calcType", "")}"]')

    # Declarer & contract
    lines.append(f'[Declarer "{declarer_dir}"]')
    if passed_out:
        contract_str = "Pass"
    elif contract_level:
        suit_map = {"S": "S", "H": "H", "D": "D", "C": "C", "N": "NT"}
        mod_str = {"D": "X", "R": "XX"}.get(contract_mod, "")
        contract_str = f"{contract_level}{suit_map.get(contract_suit, contract_suit)}{mod_str}"
    else:
        contract_str = ""
    lines.append(f'[Contract "{contract_str}"]')

    # Result (tricks by declarer)
    if dec_tricks is not None and declarer_dir:
        lines.append(f'[Result "{dec_tricks}"]')

    # Score
    if score_val is not None:
        sign = "+" if score_val > 0 else ""
        lines.append(f'[Score "NS {sign}{score_val}"]')

    # Auction
    lines.append(f'[Auction "{dealer_short}"]')

    # Build annotated bid list
    annotated_bids  = []
    auction_footnotes = []
    for call in bg:
        bid = _pbn_bid(call["bv"])
        expl = call.get("expl", {})
        alerted = call.get("al") == "t" or bool(expl)
        if alerted:
            bid += "!"
            expl_text = next(iter(expl.values()), "") if isinstance(expl, dict) else ""
            if expl_text:
                auction_footnotes.append(f"; {bid.rstrip('!')}: {expl_text}")
        annotated_bids.append((call["d"], bid))

    # Lay out in 4-column rows (dealer first, rotate to match PBN convention)
    cols  = ["W", "N", "E", "S"]
    start = cols.index(dealer_short)
    order = cols[start:] + cols[:start]

    grid    = []
    cur_row = [""] * 4
    col_ptr = 0
    for direction, bid in annotated_bids:
        col = order.index(direction)
        cur_row[col] = bid
        col_ptr += 1
        if col_ptr == 4:
            grid.append(cur_row[:])
            cur_row  = [""] * 4
            col_ptr  = 0
    if any(cur_row):
        grid.append(cur_row)

    for row in grid:
        lines.append(" ".join(cell if cell else "-" for cell in row))
    lines.extend(auction_footnotes)

    # Play
    tricks, claim = extract_tricks(events)
    if tricks:
        opening_leader = tricks[0]["leader"]
        lines.append(f'[Play "{opening_leader}"]')
        for trick in tricks:
            # Fixed N-E-S-W column order, '-' for unplayed cards
            row_cards = []
            for d in ["N", "E", "S", "W"]:
                if d in trick["cards"]:
                    suit, rank = trick["cards"][d]
                    row_cards.append(suit + RANK_DISPLAY[rank])
                else:
                    row_cards.append("-")
            lines.append(" ".join(row_cards))
        if claim:
            lines.append("*")
        lines.append("")

    return "\n".join(lines)

# ---------------------------------------------------------------------------
# LIN formatter
# ---------------------------------------------------------------------------

def _lin_hand(holding_list: list[str]) -> str:
    """Format [spades, hearts, diamonds, clubs] as 'S{s}H{h}D{d}C{c}', omitting void suits."""
    suits   = "SHDC"
    result  = ""
    for suit_letter, holding in zip(suits, holding_list):
        if holding:
            result += suit_letter + holding
    return result

def _lin_bid(bv: str) -> str:
    """Convert internal bid code to LIN string."""
    if bv == "P":           return "p"
    if bv in ("X", "D"):   return "d"   # API uses "D" for Double
    if bv == "R":           return "r"
    # "S4" → "4S", "N1" → "1N"
    return bv[1:] + bv[0]

def to_lin(data: dict) -> str:
    """Generate BBO LIN output for the board."""
    session       = data["session"]
    board_number  = data["board_number"]
    hands         = data["hands"]
    ps            = data["ps"]
    bg            = data["bg"]
    dealer        = data["dealer"]
    vulnerability = data["vulnerability"]
    declarer_dir  = data["declarer_dir"]
    dec_tricks    = data["dec_tricks"]
    events        = data["events"]

    dealer_short = dealer[0] if dealer else "N"

    parts = []

    # Event header: vg|event,segment,round,scoring,first_board,last_board|
    event_name = " - ".join(filter(None, [
        session.get("tournamentName", ""),
        session.get("eventName", ""),
    ]))
    segment  = session.get("segmentName", "")
    scoring  = session.get("calcType", "")
    round_num = data["round_num"]
    parts.append(f"vg|{event_name},{segment},{round_num},{scoring},{board_number},{board_number}|")

    # Location and date as a note
    location = session.get("location", "")
    date_str = (session.get("startDateTime") or "")[:10]
    info_parts = [x for x in [location, date_str] if x]
    if info_parts:
        parts.append(f"nt|{', '.join(info_parts)}|")

    # Player names: S, W, N, E order
    player_names = [
        (ps.get(d, {}) or {}).get("name", "")
        for d in ["S", "W", "N", "E"]
    ]
    parts.append(f"pn|{','.join(player_names)}|")
    parts.append("st||")

    # Deal: md|{dealer_code}{S_hand},{W_hand},{N_hand},|
    # dealer code: 1=S, 2=W, 3=N, 4=E
    dealer_code = {"S": 1, "W": 2, "N": 3, "E": 4}[dealer_short]
    parts.append(
        f"md|{dealer_code}{_lin_hand(hands['S'])},{_lin_hand(hands['W'])},{_lin_hand(hands['N'])},|"
    )

    parts.append("rh||")
    parts.append(f"ah|Board {board_number}|")

    # Vulnerability
    vul_lin = {"NONE": "o", "NORTH_SOUTH": "n", "EAST_WEST": "e", "BOTH": "b", "ALL": "b"}
    parts.append(f"sv|{vul_lin.get(vulnerability, 'o')}|")

    # Bidding
    for call in bg:
        parts.append(f"mb|{_lin_bid(call['bv'])}|")
        expl = call.get("expl", {})
        if expl:
            expl_text = next(iter(expl.values()), "") if isinstance(expl, dict) else str(expl)
            if expl_text:
                parts.append(f"an|{expl_text}|")

    parts.append("pg||\n")

    # Play
    tricks, _ = extract_tricks(events)
    for trick in tricks:
        leader = trick["leader"]
        cur_dir = leader
        for _ in range(4):
            if cur_dir in trick["cards"]:
                suit, rank = trick["cards"][cur_dir]
                parts.append(f"pc|{suit}{RANK_DISPLAY[rank]}|")
            cur_dir = CLOCKWISE[cur_dir]
        if trick["winner"] is not None:
            parts.append("pg||\n")

    # Claim or end
    if dec_tricks is not None and declarer_dir:
        parts.append(f"mc|{dec_tricks}|")

    return "".join(parts) + "\n"

# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main() -> None:
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("url", help="Replay URL (quoted)")
    p.add_argument("--output", "-o", default="board_replay.txt",
                   help="Output text file (default: board_replay.txt); "
                        ".pbn and .lin files are derived from the same base name")
    args = p.parse_args()

    http = make_http()
    data = fetch_board_data(args.url, http)

    base, _ = os.path.splitext(args.output)
    txt_path = args.output
    pbn_path = base + ".pbn"
    lin_path = base + ".lin"

    txt = format_txt(data)
    with open(txt_path, "w", encoding="utf-8") as f:
        f.write(txt)
    print(f"Written to {txt_path!r}", file=sys.stderr)

    pbn = to_pbn(data)
    with open(pbn_path, "w", encoding="utf-8") as f:
        f.write(pbn)
    print(f"Written to {pbn_path!r}", file=sys.stderr)

    lin = to_lin(data)
    with open(lin_path, "w", encoding="utf-8") as f:
        f.write(lin)
    print(f"Written to {lin_path!r}", file=sys.stderr)

    # Print text to terminal, replacing symbols the console codec can't handle
    sys.stdout.buffer.write(txt.encode(sys.stdout.encoding, errors="replace") + b"\n")

if __name__ == "__main__":
    main()
