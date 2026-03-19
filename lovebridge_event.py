#!/usr/bin/env python
"""
LoveBridge Event Exporter
=========================
Fetches all board plays for one or more mini-sessions and writes per-session files
plus a single combined CSV.

Output layout (base directory controlled by --out, default: output/)
  {out}/archive/{mid}.csv/.lin/.pbn   — one file-set per archived session
  {out}/recent/{mid}.csv/.lin/.pbn    — one file-set per closed (recent) session
  {out}/lovebridge_full.csv           — combined rows from all sessions processed

Input modes
-----------
  Single URL : process one session by URL
  --archive  : fetch all ARCHIVED sessions from the REST API
  --recent   : fetch all CLOSED sessions from the WebSocket feed
  (neither)  : run both --archive and --recent

A replay URL (/screen/{serverId}/{segmentId}?screen=replay&...) is also
accepted for the single-URL mode; the miniSessionId is looked up automatically.

Usage:
  py lovebridge_event.py "https://vugraph.lovebridge.com/screen/hkcba_132898_1_1"
  py lovebridge_event.py --archive --skip-existing --workers 10
  py lovebridge_event.py --recent  --skip-existing --workers 10
  py lovebridge_event.py           --skip-existing --workers 10   # both
  py lovebridge_event.py "<url>" --out mydir
"""

import csv
import json
import os
import sys
import time
import argparse
import unicodedata
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import TypedDict
from urllib.parse import urlparse, parse_qs

import requests

from lovebridge_board import (
    BASE_URL,
    RANK_DISPLAY,
    CLOCKWISE,
    DIR_NAME,
    make_http,
    get_json,
    parse_card,
    _lin_hand,
    _lin_bid,
    _pbn_hand,
    _pbn_bid,
    _get_doubled,
    _derive_contract_from_bg,
    extract_tricks,
    find_mini_session_id,
    fetch_board,
    fetch_watch,
    fetch_pair_frequencies,
    fetch_team_frequencies,
)

# ---------------------------------------------------------------------------
# Data structure
# ---------------------------------------------------------------------------

class BoardPlay(TypedDict):
    board_number:   int
    table_id:       str                     # "o"/"c" (TEAM), "1"/"2"/... (PAIR)
    ns_reg_id:      int
    ew_reg_id:      int | None
    ns_name:        str
    ew_name:        str
    players:        dict[str, str]          # dir → player name
    hands:          dict[str, list[str]]    # dir → [spades, hearts, diamonds, clubs]
    dealer:         str                     # single char: "N"/"E"/"S"/"W"
    vulnerability:  str                     # "NONE"/"NORTH_SOUTH"/"EAST_WEST"/"BOTH"
    bg:             list[dict]              # bid list from FULL event
    events:         list[dict]              # full raw event stream
    contract_level: str
    contract_suit:  str
    declarer_dir:   str
    passed_out:     bool
    doubled:        str                     # "" / "X" / "XX"
    dec_tricks:     int | None
    raw_score_ns:   int | None
    net_score_ns:   int | None              # IMPs or MPs (from END_GAME uval)
    unit_str:       str                     # "IMP", "MP", …
    lead:           str                     # opening lead card, e.g. "HJ" (empty if no play)
    play_seq:       str                     # all played cards, "_"-joined

# ---------------------------------------------------------------------------
# URL parsing
# ---------------------------------------------------------------------------

def resolve_mini_session_id(http: requests.Session, url: str) -> tuple[str, dict]:
    """
    Accept either:
      - Session URL:  /screen/{miniSessionId}
      - Replay URL:   /screen/{serverId}/{segmentId}?screen=replay&...

    Returns (mini_session_id, session_dict).
    """
    parsed = urlparse(url)
    parts  = parsed.path.strip("/").split("/")

    if not parts or parts[0] != "screen":
        raise ValueError(f"Not a LoveBridge screen URL: {url!r}")

    if len(parts) == 2:
        # Session URL: /screen/{miniSessionId}
        mini_session_id = parts[1]
        return mini_session_id, _fetch_session_by_id(http, mini_session_id)

    if len(parts) == 3:
        # Replay URL: /screen/{serverId}/{segmentId}?...
        server_id  = parts[1]
        segment_id = int(parts[2])
        mini_session_id, session = find_mini_session_id(http, server_id, segment_id)
        return mini_session_id, session

    raise ValueError(f"Unexpected URL path: {parsed.path!r}")


def _fetch_session_by_id(http: requests.Session, mini_session_id: str) -> dict:
    """Look up the session metadata dict for a known miniSessionId."""
    data = get_json(http, f"{BASE_URL}/api/archive/miniSessions")
    if not isinstance(data, list):
        raise ValueError("Unexpected response for miniSessions")
    for s in data:
        if s.get("miniSessionId") == mini_session_id:
            return s
    raise ValueError(f"miniSessionId {mini_session_id!r} not found in archive")

# ---------------------------------------------------------------------------
# API helpers
# ---------------------------------------------------------------------------

def _fetch_registrations(http: requests.Session, mini_session_id: str) -> list[dict]:
    data = get_json(http, f"{BASE_URL}/api/archive/registrations/{mini_session_id}")
    return data if isinstance(data, list) else []


def _clean(name: str) -> str:
    """Strip HTML entities and normalize to plain ASCII (drop accents/diacritics)."""
    name = name.replace("&nbsp;", " ").replace("\u00a0", " ")
    return unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode("ascii")

# ---------------------------------------------------------------------------
# Parse one watch stream into a BoardPlay
# ---------------------------------------------------------------------------

def _parse_board_play(
    events:       list[dict],
    board_data:   dict,
    ns_reg_id:    int,
    ew_reg_id:    int | None,
    ns_name:      str,
    ew_name:      str,
    board_number: int,
    table_id:     str,
) -> BoardPlay:
    """Build a BoardPlay from a raw event stream + board-detail dict."""
    _key_payloads: dict[str, dict] = {}
    for _e in events:
        if _e["tt"] in ("FULL", "END_GAME", "END_AUCTION"):
            _key_payloads[_e["tt"]] = _e["payload"]
    full     = _key_payloads.get("FULL", {})
    end_game = _key_payloads.get("END_GAME", {})
    end_auc  = _key_payloads.get("END_AUCTION", {})

    # Team/pair names from FULL are authoritative (override caller-supplied values).
    # TEAM events carry names in tmDto.hteam/vteam; PAIR events use pairs/regs.
    tm = full.get("tmDto", {})
    if tm:
        hteam = tm.get("hteam", {})
        vteam = tm.get("vteam", {})
        h_rid  = hteam.get("registrationId")
        v_rid  = vteam.get("registrationId")
        h_name = _clean(str(hteam.get("name", "")))
        v_name = _clean(str(vteam.get("name", "")))
        # Determine which team is NS based on the registration ID we fetched with
        if h_rid == ns_reg_id:
            ns_name = h_name or ns_name
            ew_name = v_name or ew_name
            if v_rid is not None:
                ew_reg_id = int(v_rid)
        elif v_rid == ns_reg_id:
            ns_name = v_name or ns_name
            ew_name = h_name or ew_name
            if h_rid is not None:
                ew_reg_id = int(h_rid)
        else:
            # Fallback: assign by position
            if h_name:
                ns_name = h_name
            if v_name:
                ew_name = v_name
            if v_rid is not None:
                ew_reg_id = int(v_rid)
    else:
        # PAIR event: names from pairs/regs
        pairs_from_event: dict = full.get("pairs", {})
        if pairs_from_event.get("N"):
            ns_name = _clean(str(pairs_from_event["N"]))
        if pairs_from_event.get("E"):
            ew_name = _clean(str(pairs_from_event["E"]))
        regs_from_event: dict = full.get("regs", {})
        if regs_from_event.get("E") is not None:
            ew_reg_id = int(regs_from_event["E"])

    ps: dict = full.get("ps", {})
    players: dict[str, str] = {
        d: _clean((ps.get(d) or {}).get("name", ""))
        for d in ("N", "E", "S", "W")
    }

    board_hands_raw = board_data.get("hands", {})
    dir_map = {"NORTH": "N", "EAST": "E", "SOUTH": "S", "WEST": "W"}
    hands: dict[str, list[str]] = {
        short: board_hands_raw.get(long, ["", "", "", ""])
        for long, short in dir_map.items()
    }

    raw_dealer = board_data.get("dealer", full.get("d", "N")) or "N"
    dealer     = raw_dealer[0]                       # "NORTH" → "N"
    vulnerability = board_data.get("vulnerability", "NONE")
    bg: list[dict] = full.get("bg", [])

    if end_auc:
        contract_suit  = end_auc.get("suit", "")
        contract_level = end_auc.get("level", "")
        declarer_dir   = end_auc.get("dec", "")
        passed_out     = end_auc.get("pass", "f") == "t"
    else:
        contract_suit = contract_level = declarer_dir = ""
        passed_out = False

    # Cross-validate: full contract from END_AUCTION vs. derived from bg auction
    _MOD_TO_DBL = {"D": "X", "R": "XX"}
    mod_val = end_auc.get("mod", "") if end_auc else ""
    if end_auc:
        bg_level, bg_suit, bg_dec, bg_passed = _derive_contract_from_bg(bg)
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
            doubled_from_mod = _MOD_TO_DBL.get(mod_val, "")
            doubled_from_bg  = _get_doubled(bg)
            if doubled_from_mod != doubled_from_bg:
                mismatches.append(
                    f"doubled: END_AUCTION.mod={mod_val!r} → {doubled_from_mod!r} bg={doubled_from_bg!r}"
                )
        if mismatches:
            print(
                f"  WARNING board {board_number} ns={ns_reg_id}: contract mismatch — "
                + "; ".join(mismatches),
                file=sys.stderr,
            )
    doubled = _MOD_TO_DBL.get(mod_val, "") if end_auc else _get_doubled(bg)

    return BoardPlay(
        board_number   = board_number,
        table_id       = table_id,
        ns_reg_id      = ns_reg_id,
        ew_reg_id      = ew_reg_id,
        ns_name        = ns_name,
        ew_name        = ew_name,
        players        = players,
        hands          = hands,
        dealer         = dealer,
        vulnerability  = vulnerability,
        bg             = bg,
        events         = events,
        contract_level = contract_level,
        contract_suit  = contract_suit,
        declarer_dir   = declarer_dir,
        passed_out     = passed_out,
        doubled        = doubled,
        dec_tricks     = end_game.get("trick"),
        raw_score_ns   = end_game.get("value"),
        net_score_ns   = end_game.get("uval"),
        unit_str       = (end_game.get("unit") or "").strip(),
        lead           = _lead_csv(events) or _lead_from_tr(full.get("tr") or []),
        play_seq       = _play_csv(events) or _play_from_tr(full.get("tr") or []),
    )

# ---------------------------------------------------------------------------
# Batch fetch: TEAM events
# ---------------------------------------------------------------------------

def fetch_all_team_plays(
    http:            requests.Session,
    mini_session_id: str,
    boards:          list[dict],
    reg_names:       dict[int, str],
    *,
    workers: int,
    delay:   float,
) -> list[BoardPlay]:
    """Fetch watch data for every (registration × board); keep non-empty results."""
    reg_ids = list(reg_names.keys())
    board_numbers = [b["boardNumber"] for b in boards if b.get("boardNumber") is not None]

    # Fetch board details in parallel
    def _safe_fetch_board(bn: int) -> tuple[int, dict]:
        try:
            return bn, fetch_board(http, mini_session_id, bn)
        except Exception as exc:
            print(f"  Warning: board {bn} detail failed: {exc}", file=sys.stderr)
            return bn, {}

    with ThreadPoolExecutor(max_workers=workers) as board_pool:
        board_meta: dict[int, dict] = dict(board_pool.map(_safe_fetch_board, board_numbers))

    # Build task list
    tasks: list[tuple[int, int]] = [
        (reg_id, bn) for bn in board_numbers for reg_id in reg_ids
    ]

    # Parallel watch fetches
    raw_results: list[tuple[int, int, list[dict]]] = []

    def _fetch_watch(reg_id: int, bn: int) -> tuple[int, int, list[dict]]:
        events = fetch_watch(http, mini_session_id, reg_id, bn)
        if delay:
            time.sleep(delay)
        return reg_id, bn, events

    # print(f"  Fetching {len(tasks)} watch streams (TEAM) …", file=sys.stderr)
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(_fetch_watch, r, b): (r, b) for r, b in tasks}
        done = 0
        for future in as_completed(futures):
            reg_id, bn = futures[future]
            done += 1
            try:
                r, b, events = future.result()
                if events:
                    raw_results.append((r, b, events))
                # print(
                #     f"  [{done:>4}/{len(tasks)}] reg={r} board={b} "
                #     f"{'ok' if events else 'empty'}",
                #     file=sys.stderr,
                # )
            except Exception as exc:
                print(f"  [{done:>4}/{len(tasks)}] ERROR reg={reg_id} board={bn}: {exc}", file=sys.stderr)

    # Parse all watch streams — _parse_board_play reads tmDto to set ew_reg_id
    by_board: dict[int, list[tuple[int, list[dict]]]] = {}
    for reg_id, bn, events in raw_results:
        by_board.setdefault(bn, []).append((reg_id, events))
    for bn in by_board:
        by_board[bn].sort(key=lambda x: x[0])

    raw_plays: list[BoardPlay] = []
    for bn, table_list in by_board.items():
        bdata = board_meta.get(bn, {})
        for ns_reg_id, events in table_list:
            ns_name = reg_names.get(ns_reg_id, str(ns_reg_id))
            raw_plays.append(_parse_board_play(
                events, bdata, ns_reg_id, None,
                ns_name, "", bn, "?",   # table_id assigned below
            ))

    # Re-group by (board_number, match_pair) so that "o"/"c" are assigned
    # within each match rather than globally across all simultaneous matches.
    TABLE_IDS = ["o", "c", "3", "4", "5", "6"]
    match_groups: dict[tuple[int, tuple[int, int]], list[BoardPlay]] = {}
    for play in raw_plays:
        key = (play["board_number"], _match_key(play))
        match_groups.setdefault(key, []).append(play)

    plays: list[BoardPlay] = []
    for group in match_groups.values():
        group.sort(key=lambda p: p["ns_reg_id"])
        for idx, play in enumerate(group):
            play["table_id"] = TABLE_IDS[idx] if idx < len(TABLE_IDS) else str(idx + 1)
            plays.append(play)

    plays.sort(key=lambda p: (p["board_number"], p["ns_reg_id"]))

    # Supplement leads from team-frequencies for tables where the watch stream
    # had no PLAY_CARD events (replay not available but lead was still recorded).
    tf_leads: dict[tuple[int, int], str] = {}
    for bn in board_numbers:
        for entry in fetch_team_frequencies(http, mini_session_id, bn):
            regs = entry.get("registrations", {})
            for reg_key, result_key in (("HOME", "openResult"), ("VISITING", "closedResult")):
                reg_id = regs.get(reg_key)
                lead   = (entry.get(result_key) or {}).get("lead") or ""
                if reg_id and lead:
                    tf_leads[(bn, reg_id)] = lead

    for play in plays:
        if not play["lead"]:
            tf_lead = tf_leads.get((play["board_number"], play["ns_reg_id"]))
            if tf_lead:
                play["lead"] = tf_lead

    return plays

# ---------------------------------------------------------------------------
# Batch fetch: PAIR events
# ---------------------------------------------------------------------------

def fetch_all_pair_plays(
    http:            requests.Session,
    mini_session_id: str,
    boards:          list[dict],
    reg_names:       dict[int, str],
    *,
    workers: int,
    delay:   float,
) -> list[BoardPlay]:
    """Fetch pair-frequencies then per-table watch data for a PAIR event."""
    board_numbers = [b["boardNumber"] for b in boards if b.get("boardNumber") is not None]

    # Fetch board details and pair-frequencies concurrently
    def _safe_fetch_board(bn: int) -> tuple[int, dict]:
        try:
            return bn, fetch_board(http, mini_session_id, bn)
        except Exception as exc:
            print(f"  Warning: board {bn} detail failed: {exc}", file=sys.stderr)
            return bn, {}

    def _fetch_freqs(bn: int) -> tuple[int, list[dict]]:
        return bn, fetch_pair_frequencies(http, mini_session_id, bn)

    with ThreadPoolExecutor(max_workers=workers) as prep_pool:
        board_futs = [prep_pool.submit(_safe_fetch_board, bn) for bn in board_numbers]
        freq_futs  = [prep_pool.submit(_fetch_freqs, bn)      for bn in board_numbers]
        board_meta:  dict[int, dict]       = dict(f.result() for f in board_futs)
        board_freqs: dict[int, list[dict]] = dict(f.result() for f in freq_futs)

    # Build task list: (ns_id, ew_id, board_number, table_index)
    tasks: list[tuple[int, int | None, int, int]] = []
    for bn, freqs in board_freqs.items():
        for idx, freq in enumerate(freqs):
            regs  = freq.get("registrations", {})
            ns_id: int | None = regs.get("N-S")
            ew_id: int | None = regs.get("E-W")
            if ns_id is not None:
                tasks.append((ns_id, ew_id, bn, idx + 1))

    # Parallel watch fetches
    raw_results: list[tuple[int, int | None, int, int, list[dict]]] = []

    def _fetch_watch(ns_id: int, ew_id: int | None, bn: int, idx: int) -> tuple[int, int | None, int, int, list[dict]]:
        events = fetch_watch(http, mini_session_id, ns_id, bn)
        if delay:
            time.sleep(delay)
        return ns_id, ew_id, bn, idx, events

    # print(f"  Fetching {len(tasks)} watch streams (PAIR) …", file=sys.stderr)
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(_fetch_watch, ns, ew, bn, idx): (ns, bn) for ns, ew, bn, idx in tasks}
        done = 0
        for future in as_completed(futures):
            ns_id, bn = futures[future]
            done += 1
            try:
                ns, ew, board_num, idx, events = future.result()
                raw_results.append((ns, ew, board_num, idx, events))
                # print(
                #     f"  [{done:>4}/{len(tasks)}] ns={ns} board={board_num} "
                #     f"{'ok' if events else 'empty'}",
                #     file=sys.stderr,
                # )
            except Exception as exc:
                print(f"  [{done:>4}/{len(tasks)}] ERROR ns={ns_id} board={bn}: {exc}", file=sys.stderr)

    plays: list[BoardPlay] = []
    for ns_id, ew_id, bn, table_idx, events in raw_results:
        if not events:
            continue
        bdata   = board_meta.get(bn, {})
        ns_name = reg_names.get(ns_id, str(ns_id))
        ew_name = reg_names.get(ew_id, str(ew_id)) if ew_id is not None else ""
        plays.append(_parse_board_play(
            events, bdata, ns_id, ew_id,
            ns_name, ew_name, bn, str(table_idx),
        ))

    plays.sort(key=lambda p: (p["board_number"], int(p["table_id"]) if p["table_id"].isdigit() else 0))
    return plays

# ---------------------------------------------------------------------------
# Conversion utilities
# ---------------------------------------------------------------------------

def _bid_to_csv(bv: str) -> str:
    """'S4'→'4S', 'N1'→'1N', 'P'→'P', 'X'/'D'→'X', 'R'→'XX'."""
    if bv == "P":           return "P"
    if bv in ("X", "D"):   return "X"   # API uses "D" for Double
    if bv == "R":           return "XX"
    return f"{bv[1:]}{bv[0]}"       # suit{level} → {level}suit


def _contract_to_csv(level: str, suit: str, doubled: str, passed_out: bool) -> str:
    if passed_out:
        return "AP"
    if not level:
        return ""
    return f"{level}{suit}{doubled}"   # e.g. "3N", "4HX", "2DXX"


def _auction_to_csv(bg: list[dict]) -> str:
    return "-".join(_bid_to_csv(c["bv"]) for c in bg)


def _bidding_md(bg: list[dict]) -> str:
    """Markdown list of alerted/annotated bids."""
    notes: list[str] = []
    counter = 0
    for call in bg:
        alerted  = call.get("al") == "t"
        expl     = call.get("expl", {})
        if alerted or expl:
            counter += 1
            expl_text = next(iter(expl.values()), "") if isinstance(expl, dict) else str(expl)
            tag = f"- ({counter}) {_bid_to_csv(call['bv'])}: "
            notes.append(tag + (expl_text if expl_text else "[alerted]"))
    return "\n".join(notes)


def _vul_to_csv(vul: str) -> str:
    return {"NONE": "Z", "NORTH_SOUTH": "N", "EAST_WEST": "E", "BOTH": "B", "ALL": "B"}.get(vul, "Z")


def _vul_to_lin(vul: str) -> str:
    return {"NONE": "o", "NORTH_SOUTH": "n", "EAST_WEST": "e", "BOTH": "b", "ALL": "b"}.get(vul, "o")


def _vul_to_pbn(vul: str) -> str:
    return {"NONE": "None", "NORTH_SOUTH": "NS", "EAST_WEST": "EW", "BOTH": "Both", "ALL": "Both"}.get(vul, "None")


def _scoring_form(session: dict) -> str:
    stype = session.get("type", "")
    calc  = session.get("calcType", "")
    if stype == "TEAM" and calc == "IMP":  return "IMPs"
    if stype == "PAIR" and calc == "IMP":  return "IMP_Pairs"
    if calc == "MP":                        return "MPs"
    if calc == "BAM":                       return "BAM"
    return calc or "IMPs"


def _scoring_code(session: dict) -> str:
    return {"IMP": "I", "MP": "M", "BAM": "B"}.get(session.get("calcType", ""), "I")


def _result_str(dec_tricks: int | None, declarer_dir: str, level: str, passed_out: bool) -> str:
    if passed_out or dec_tricks is None or not level or not declarer_dir:
        return ""
    tricks_needed = 6 + int(level)
    diff = dec_tricks - tricks_needed
    if diff == 0:   return "="
    if diff > 0:    return f"+{diff}"
    return str(diff)


def _rs_code(play: BoardPlay) -> str:
    """LIN rs| entry for one board-at-table, e.g. '3NN=', '4SEx-2'."""
    if play["passed_out"]:
        return "Pass"
    level = play["contract_level"]
    suit  = play["contract_suit"]
    dec   = play["declarer_dir"]
    if not level or not dec:
        return ""
    dbl   = {"": "", "X": "x", "XX": "xx"}.get(play["doubled"], "")
    res   = _result_str(play["dec_tricks"], dec, level, False)
    return f"{level}{suit}{dec}{dbl}{res}"


def _hands_to_csv(hands: dict[str, list[str]]) -> str:
    """'S:{south} {west} {north}' (E omitted per example convention)."""
    def fmt(h: list[str]) -> str:
        return ".".join(s or "" for s in h)
    return f"S:{fmt(hands['S'])} {fmt(hands['W'])} {fmt(hands['N'])}"


def _play_csv(events: list[dict]) -> str:
    """All played cards as 'S4_H3_…' in play order."""
    cards: list[str] = []
    for evt in events:
        if evt["tt"] == "PLAY_CARD":
            _, suit, rank = parse_card(evt["payload"]["c"])
            cards.append(suit + RANK_DISPLAY[rank])
    return "_".join(cards)


def _lead_csv(events: list[dict]) -> str:
    for evt in events:
        if evt["tt"] == "PLAY_CARD":
            _, suit, rank = parse_card(evt["payload"]["c"])
            return suit + RANK_DISPLAY[rank]
    return ""


def _lead_from_tr(tr: list[str]) -> str:
    """Extract opening lead from the FULL-event tr trick sequence.

    Each tr entry is '{leader},{dir}{suit}{rank},…,{winner}' (complete trick)
    or '{leader},{dir}{suit}{rank},…' (incomplete / claim).  The first card
    of the first trick is the opening lead.
    """
    if not tr:
        return ""
    parts = tr[0].split(",")
    if len(parts) < 2:
        return ""
    try:
        _, suit, rank = parse_card(parts[1])
        return suit + RANK_DISPLAY[rank]
    except Exception:
        return ""


def _play_from_tr(tr: list[str]) -> str:
    """Reconstruct play sequence from the FULL-event tr trick sequence."""
    cards: list[str] = []
    for trick in tr:
        parts = trick.split(",")
        # parts[0] = leader direction; parts[-1] = winner direction (1 char) for
        # complete tricks, or a card code for incomplete tricks.
        card_parts = parts[1:]
        if card_parts and len(card_parts[-1]) == 1:
            card_parts = card_parts[:-1]      # strip winner direction
        for code in card_parts:
            try:
                _, suit, rank = parse_card(code)
                cards.append(suit + RANK_DISPLAY[rank])
            except Exception:
                pass
    return "_".join(cards)

# ---------------------------------------------------------------------------
# CSV builder
# ---------------------------------------------------------------------------

CSV_FIELDS = [
    "EventName", "MatchName", "EventLocation", "MatchDate", "ScoringForm",
    "FilePath", "DealNum", "Dealer", "Vulnerability", "Hands", "DDS",
    "TableID", "North", "East", "South", "West",
    "Lead", "Contract", "Declarer", "TricksMade", "RawScoreNS",
    "Auction", "Play", "BiddingMD", "Commentary", "NSScore", "EWScore",
]


def _match_key(play: BoardPlay) -> tuple[int, int]:
    """Canonical (lo, hi) registration-ID key identifying a match."""
    ns = play["ns_reg_id"]
    ew = play.get("ew_reg_id") or 0
    return (min(ns, ew), max(ns, ew))


def _group_plays_by_match(
    plays: list[BoardPlay],
) -> list[tuple[str, str, list[BoardPlay]]]:
    """Group plays by unique team pair.

    Returns a list of (team1, team2, match_plays) in encounter order.
    team1/team2 are taken from the open-room play (table_id=="o"), which has
    the canonical NS/EW assignment for the match.
    """
    groups: dict[tuple[int, int], list[BoardPlay]] = {}
    for play in plays:
        groups.setdefault(_match_key(play), []).append(play)
    result: list[tuple[str, str, list[BoardPlay]]] = []
    for match_plays in groups.values():
        open_p = next((p for p in match_plays if p.get("table_id") == "o"), match_plays[0])
        result.append((open_p["ns_name"], open_p["ew_name"], match_plays))
    return result


def build_csv_rows(
    plays:        list[BoardPlay],
    session:      dict,
    lin_filepath: str,
    match_groups: list[tuple[str, str, list[BoardPlay]]] | None = None,
) -> list[dict]:
    is_team    = session.get("type") == "TEAM"
    tournament = session.get("tournamentName", "")
    location   = session.get("location", "")
    date_str   = (session.get("startDateTime") or "")[:10]
    sf         = _scoring_form(session)

    # EventName = tournament only; team names belong in MatchName
    event_label = _clean(tournament or "")

    # Build a canonical match_name per unique team pair (TEAM events only).
    # The open-room play sets the canonical (team1, team2) ordering for each match.
    match_name_map: dict[tuple[int, int], str] = {}
    global_match_name = _make_match_name(session, "", "")
    if is_team:
        groups = match_groups if match_groups is not None else _group_plays_by_match(plays)
        for t1, t2, group in groups:
            mn = _make_match_name(session, t1, t2)
            for p in group:
                match_name_map[_match_key(p)] = mn

    rows: list[dict] = []
    for play in plays:
        match_name = match_name_map.get(_match_key(play), global_match_name) if is_team else global_match_name
        contract_str = _contract_to_csv(
            play["contract_level"], play["contract_suit"],
            play["doubled"], play["passed_out"],
        )
        dec_dir    = play["declarer_dir"]
        dec_tricks = play["dec_tricks"]
        tricks_made: int | str = dec_tricks if (dec_tricks is not None and dec_dir) else ""

        ns = play["net_score_ns"]
        rows.append({
            "EventName":     event_label,
            "MatchName":     match_name,
            "EventLocation": location,
            "MatchDate":     date_str,
            "ScoringForm":   sf,
            "FilePath":      lin_filepath,
            "DealNum":       play["board_number"],
            "Dealer":        play["dealer"],
            "Vulnerability": _vul_to_csv(play["vulnerability"]),
            "Hands":         _hands_to_csv(play["hands"]),
            "DDS":           "",
            "TableID":       play["table_id"],
            "North":         play["players"].get("N", ""),
            "East":          play["players"].get("E", ""),
            "South":         play["players"].get("S", ""),
            "West":          play["players"].get("W", ""),
            "Lead":          play["lead"],
            "Contract":      contract_str,
            "Declarer":      dec_dir,
            "TricksMade":    tricks_made,
            "RawScoreNS":    play["raw_score_ns"] if play["raw_score_ns"] is not None else "",
            "Auction":       _auction_to_csv(play["bg"]),
            "Play":          play["play_seq"],
            "BiddingMD":     _bidding_md(play["bg"]),
            "Commentary":    "",
            "NSScore":       ns if ns is not None else "",
            "EWScore":       (-ns) if ns is not None else "",
        })
    return rows


def write_csv(rows: list[dict], path: str) -> None:
    if not rows:
        return
    with open(path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=CSV_FIELDS)
        writer.writeheader()
        writer.writerows(rows)

# ---------------------------------------------------------------------------
# LIN builder
# ---------------------------------------------------------------------------

def _board_lin_block(play: BoardPlay, include_pn: bool = False) -> str:
    """LIN content for one board-at-table (without the qx| prefix)."""
    parts: list[str] = []

    if include_pn:
        pn_names = [play["players"].get(d, "") for d in ("S", "W", "N", "E")]
        parts.append(f"pn|{','.join(pn_names)}|")

    # Deal
    dealer_code = {"S": 1, "W": 2, "N": 3, "E": 4}.get(play["dealer"], 3)
    parts.append("st||")
    parts.append(
        f"md|{dealer_code}"
        f"{_lin_hand(play['hands']['S'])},"
        f"{_lin_hand(play['hands']['W'])},"
        f"{_lin_hand(play['hands']['N'])},|"
    )
    parts.append(f"sv|{_vul_to_lin(play['vulnerability'])}|")

    # Bidding
    for call in play["bg"]:
        parts.append(f"mb|{_lin_bid(call['bv'])}|")
        expl = call.get("expl", {})
        if expl:
            expl_text = next(iter(expl.values()), "") if isinstance(expl, dict) else str(expl)
            if expl_text:
                parts.append(f"an|{expl_text}|")
    parts.append("pg||\n")

    # Play
    tricks, _ = extract_tricks(play["events"])
    for trick in tricks:
        leader = trick["leader"]
        if leader is None:
            continue
        cur_dir: str = leader
        for _ in range(4):
            if cur_dir in trick["cards"]:
                suit, rank = trick["cards"][cur_dir]
                parts.append(f"pc|{suit}{RANK_DISPLAY[rank]}|")
            cur_dir = CLOCKWISE[cur_dir]
        if trick["winner"] is not None:
            parts.append("pg||\n")

    # Result
    dec_dir    = play["declarer_dir"]
    dec_tricks = play["dec_tricks"]
    if dec_tricks is not None and dec_dir:
        parts.append(f"mc|{dec_tricks}|")
    parts.append("pg||\n")

    return "".join(parts)


def build_lin(
    plays:        list[BoardPlay],
    session:      dict,
    match_groups: list[tuple[str, str, list[BoardPlay]]] | None = None,
) -> str:
    is_team    = session.get("type") == "TEAM"
    tournament = session.get("tournamentName", "")
    event_name = session.get("eventName", "")
    segment    = session.get("segmentName", "")
    sc         = _scoring_code(session)
    event_str  = " - ".join(filter(None, [tournament, event_name]))

    board_numbers = sorted(set(p["board_number"] for p in plays))
    first_board   = board_numbers[0]  if board_numbers else 1
    last_board    = board_numbers[-1] if board_numbers else 1

    lines: list[str] = []

    if is_team:
        # One vg|/rs|/pn| header block per match, followed by that match's boards
        groups = match_groups if match_groups is not None else _group_plays_by_match(plays)
        for team1, team2, match_plays in groups:
            match_bns = sorted(set(p["board_number"] for p in match_plays))
            fb = match_bns[0] if match_bns else first_board
            lb = match_bns[-1] if match_bns else last_board
            lines.append(
                f"vg|{event_str},{segment},{sc},{fb},{lb},"
                f"{team1},0,{team2},0|"
            )

            # rs| — interleaved: board1-open, board1-closed, board2-open, …
            by_board: dict[int, dict[str, BoardPlay]] = {}
            for p in match_plays:
                by_board.setdefault(p["board_number"], {})[p["table_id"]] = p
            rs_parts: list[str] = []
            for bn in match_bns:
                for tid in ("o", "c"):
                    bp = by_board.get(bn, {}).get(tid)
                    rs_parts.append(_rs_code(bp) if bp else "")
            lines.append(f"rs|{','.join(rs_parts)}|")

            # pn| — open room (S,W,N,E) then closed room
            open_plays   = [p for p in match_plays if p["table_id"] == "o"]
            closed_plays = [p for p in match_plays if p["table_id"] == "c"]
            pn: list[str] = []
            if open_plays:
                pn += [open_plays[0]["players"].get(d, "") for d in ("S", "W", "N", "E")]
            if closed_plays:
                pn += [closed_plays[0]["players"].get(d, "") for d in ("S", "W", "N", "E")]
            lines.append(f"pn|{','.join(pn)}|")
            lines.append("pg||")

            for play in sorted(match_plays, key=lambda p: (p["board_number"], p["table_id"])):
                block = _board_lin_block(play, include_pn=False)
                lines.append(f"\nqx|{play['table_id']}{play['board_number']}|{block}")

    else:
        rs_parts = [_rs_code(p) for p in plays]
        lines.append(f"vg|{event_str},{segment},{sc},{first_board},{last_board}|")
        lines.append(f"rs|{','.join(rs_parts)}|")
        lines.append("pg||")

        for play in plays:
            block = _board_lin_block(play, include_pn=True)
            lines.append(f"\nqx|{play['table_id']}{play['board_number']}|{block}")

    return "\n".join(lines) + "\n"

# ---------------------------------------------------------------------------
# PBN builder
# ---------------------------------------------------------------------------

def build_pbn(
    plays:        list[BoardPlay],
    session:      dict,
    match_groups: list[tuple[str, str, list[BoardPlay]]] | None = None,
) -> str:
    is_team    = session.get("type") == "TEAM"
    tournament = session.get("tournamentName", "")
    event_name = session.get("eventName", "")
    segment    = session.get("segmentName", "")
    location   = session.get("location", "")
    date_str   = (session.get("startDateTime") or "")[:10].replace("-", ".")
    scoring    = session.get("calcType", "")
    event_str  = " - ".join(filter(None, [tournament, event_name, segment]))

    SUIT_MAP_PBN = {"S": "S", "H": "H", "D": "D", "C": "C", "N": "NT"}
    DBL_MAP_PBN  = {"": "", "X": "X", "XX": "XX"}

    records: list[str] = []
    first_overall = True

    _groups = (match_groups if match_groups is not None else _group_plays_by_match(plays)) if is_team else [("", "", plays)]
    for home_team, visit_team, match_plays in _groups:
        first_in_match = True

        for play in sorted(match_plays, key=lambda p: (p["board_number"], p["table_id"])):
            dealer    = play["dealer"]
            compass   = ["N", "E", "S", "W"]
            start     = compass.index(dealer)
            dir_order = compass[start:] + compass[:start]

            rec: list[str] = []

            if first_overall:
                rec += ["% PBN 2.1", "% EXPORT", "%"]

            # Event/Site repeat "#" within a match but reset at each new match
            rec.append(f'[Event "{event_str if first_in_match else "#"}"]')
            rec.append(f'[Site "{location if first_in_match else "#"}"]')
            rec.append(f'[Date "{date_str}"]')
            rec.append(f'[Board "{play["board_number"]}"]')

            for d in ("W", "N", "E", "S"):
                rec.append(f'[{DIR_NAME[d]} "{play["players"].get(d, "")}"]')

            rec.append(f'[Dealer "{dealer}"]')
            rec.append(f'[Vulnerable "{_vul_to_pbn(play["vulnerability"])}"]')

            deal_hands = " ".join(_pbn_hand(play["hands"][d]) for d in dir_order)
            rec.append(f'[Deal "{dealer}:{deal_hands}"]')

            rec.append(f'[Scoring "{scoring}"]')
            rec.append(f'[Declarer "{play["declarer_dir"]}"]')

            if play["passed_out"]:
                contract_str = "Pass"
            elif play["contract_level"]:
                contract_str = (
                    f"{play['contract_level']}"
                    f"{SUIT_MAP_PBN.get(play['contract_suit'], play['contract_suit'])}"
                    f"{DBL_MAP_PBN.get(play['doubled'], '')}"
                )
            else:
                contract_str = ""
            rec.append(f'[Contract "{contract_str}"]')

            dec_tricks = play["dec_tricks"]
            dec_dir    = play["declarer_dir"]
            if dec_tricks is not None and dec_dir:
                rec.append(f'[Result "{dec_tricks}"]')

            raw = play["raw_score_ns"]
            if raw is not None:
                sign = "+" if raw > 0 else ""
                rec.append(f'[Score "NS {sign}{raw}"]')

            if is_team:
                rec.append(f'[HomeTeam "{home_team if first_in_match else "#"}"]')
                rec.append(f'[VisitTeam "{visit_team if first_in_match else "#"}"]')
                room = "Open" if play["table_id"] == "o" else "Closed"
                rec.append(f'[Room "{room}"]')

            rec.append(f'[Table "{play["table_id"]}"]')

            # Auction — 4-column grid, W/N/E/S from dealer
            cols      = ["W", "N", "E", "S"]
            auc_start = cols.index(dealer)
            order     = cols[auc_start:] + cols[:auc_start]
            rec.append(f'[Auction "{dealer}"]')

            annotated: list[tuple[str, str]] = []
            footnotes: list[str] = []
            for call in play["bg"]:
                bid  = _pbn_bid(call["bv"])
                expl = call.get("expl", {})
                if call.get("al") == "t" or expl:
                    bid += "!"
                    expl_text = next(iter(expl.values()), "") if isinstance(expl, dict) else ""
                    if expl_text:
                        footnotes.append(f"; {bid.rstrip('!')}: {expl_text}")
                annotated.append((call["d"], bid))

            grid: list[list[str]] = []
            cur_row = [""] * 4
            col_ptr = 0
            for direction, bid in annotated:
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
                rec.append(" ".join(cell if cell else "-" for cell in row))
            rec.extend(footnotes)

            # Play — N/E/S/W column order
            tricks, claim = extract_tricks(play["events"])
            if tricks:
                rec.append(f'[Play "{tricks[0]["leader"]}"]')
                for trick in tricks:
                    row_cards: list[str] = []
                    for d in ("N", "E", "S", "W"):
                        if d in trick["cards"]:
                            suit, rank = trick["cards"][d]
                            row_cards.append(suit + RANK_DISPLAY[rank])
                        else:
                            row_cards.append("-")
                    rec.append(" ".join(row_cards))
                if claim:
                    rec.append("*")
                rec.append("")

            records.append("\n".join(rec))
            first_overall = False
            first_in_match = False

    return "\n\n".join(records) + "\n"

# ---------------------------------------------------------------------------
# Dry-run helper
# ---------------------------------------------------------------------------

_SUPPRESS_NAMES = {"Session", "Results"}

def _make_match_name(session: dict, team1: str = "", team2: str = "") -> str:
    """Compose MatchName: event | segment | session-name [| team1 vs team2 (TEAM)]."""
    event_name = _clean(session.get("eventName", "") or "")
    segment    = _clean(session.get("segmentName", "") or "")
    sess_name  = _clean(session.get("name", "") or "")
    # Suppress generic/redundant name parts
    if segment in _SUPPRESS_NAMES:
        segment = ""
    if sess_name in _SUPPRESS_NAMES:
        sess_name = ""
    if sess_name == segment:
        sess_name = ""
    base = " | ".join(filter(None, [event_name, segment, sess_name]))
    if session.get("type") == "TEAM" and (team1 or team2):
        teams = f"{team1} vs {team2}" if (team1 and team2) else (team1 or team2)
        return f"{base} | {teams}" if base else teams
    return base



# ---------------------------------------------------------------------------
# Core per-session export (shared by single-URL and bulk modes)
# ---------------------------------------------------------------------------

def _export_session(
    http:            requests.Session,
    mini_session_id: str,
    session:         dict,
    args:            argparse.Namespace,
    *,
    output_base:     str | None = None,
) -> list[dict]:
    """Fetch play data for one mini-session; write LIN + PBN; return CSV rows.

    Returns an empty list when no play data was found (or dry-run).
    output_base sets the LIN/PBN path prefix; default: output/{mini_session_id}.
    CSV is NOT written here — callers decide (per-session or combined).
    """
    print(
        f"  type: {session.get('type', '')}  calcType: {session.get('calcType', '')}  "
        f"tournament: {session.get('tournamentName', '')}",
        file=sys.stderr,
    )

    # Fetch boards and registrations
    raw_boards = get_json(http, f"{BASE_URL}/api/archive/boards/{mini_session_id}")
    boards: list[dict] = raw_boards if isinstance(raw_boards, list) else []
    regs_raw = _fetch_registrations(http, mini_session_id)
    reg_names: dict[int, str] = {
        r["registrationId"]: _clean(r.get("name", ""))
        for r in regs_raw if "registrationId" in r
    }
    print(f"  boards: {len(boards)}   registrations: {len(reg_names)}", file=sys.stderr)

    # Fetch all table plays
    # print(
    #     f"\nFetching replay data "
    #     f"(workers={args.workers}, delay={args.delay}s) …\n",
    #     file=sys.stderr,
    # )
    session_type = session.get("type", "")
    if session_type == "TEAM":
        plays = fetch_all_team_plays(
            http, mini_session_id, boards, reg_names,
            workers=args.workers, delay=args.delay,
        )
    else:
        plays = fetch_all_pair_plays(
            http, mini_session_id, boards, reg_names,
            workers=args.workers, delay=args.delay,
        )

    # print(f"\n  Total board plays fetched: {len(plays)}", file=sys.stderr)
    if not plays:
        print("  No play data found — skipping.", file=sys.stderr)
        return []

    # Determine LIN/PBN output paths (caller is responsible for creating the directory)
    base     = output_base or os.path.join(getattr(args, "out", "output"), mini_session_id)
    os.makedirs(os.path.dirname(os.path.abspath(base)), exist_ok=True)
    lin_path = base + ".lin"
    pbn_path = base + ".pbn"
    csv_path = base + ".csv"

    # Compute match groups once — shared by CSV, LIN, and PBN builders
    is_team = session.get("type") == "TEAM"
    match_groups = _group_plays_by_match(plays) if is_team else None

    # Build CSV rows (caller decides where to write them)
    csv_rows = build_csv_rows(plays, session, csv_path, match_groups=match_groups)
    write_csv(csv_rows, csv_path)

    # Write LIN and PBN
    # print("\nWriting LIN/PBN …", file=sys.stderr)
    lin_text = build_lin(plays, session, match_groups=match_groups)
    with open(lin_path, "w", encoding="utf-8") as f:
        f.write(lin_text)
    # print(f"  LIN : {lin_path!r}", file=sys.stderr)

    pbn_text = build_pbn(plays, session, match_groups=match_groups)
    with open(pbn_path, "w", encoding="utf-8") as f:
        f.write(pbn_text)
    # print(f"  PBN : {pbn_path!r}", file=sys.stderr)

    return csv_rows


# ---------------------------------------------------------------------------
# Single-URL export
# ---------------------------------------------------------------------------

def export_event(args: argparse.Namespace) -> None:
    http = make_http()

    print("Resolving session …", file=sys.stderr)
    mini_session_id, session = resolve_mini_session_id(http, args.url)
    print(f"  miniSessionId : {mini_session_id}", file=sys.stderr)

    os.makedirs(args.out, exist_ok=True)
    out_base = os.path.join(args.out, mini_session_id)
    csv_rows = _export_session(http, mini_session_id, session, args, output_base=out_base)
    if csv_rows:
        csv_path = out_base + ".csv"
        write_csv(csv_rows, csv_path)
        print(f"  CSV : {csv_path!r}  ({len(csv_rows)} rows)", file=sys.stderr)


# ---------------------------------------------------------------------------
# WebSocket / STOMP helpers (for --recent / CLOSED sessions)
# ---------------------------------------------------------------------------

WS_URL = "wss://vugraph.lovebridge.com/api/websocket"


def _parse_stomp_frame(raw: str) -> tuple[str, dict[str, str], str]:
    """Parse a STOMP text frame into (command, headers, body)."""
    raw = raw.rstrip("\x00")
    if "\n\n" in raw:
        header_block, body = raw.split("\n\n", 1)
    else:
        header_block, body = raw, ""
    lines   = header_block.split("\n")
    command = lines[0].strip()
    headers: dict[str, str] = {}
    for line in lines[1:]:
        if ":" in line:
            k, v = line.split(":", 1)
            headers[k.strip()] = v.strip()
    return command, headers, body


def fetch_closed_sessions() -> list[dict]:
    """
    Connect to the vugraph WebSocket STOMP feed, subscribe to /miniSessions,
    and return every session with status == "CLOSED".
    """
    try:
        import websocket
    except ImportError:
        sys.exit("websocket-client is required.  Run: pip install websocket-client")

    print("  Connecting to WebSocket …", file=sys.stderr)
    ws = websocket.create_connection(WS_URL, timeout=30)
    try:
        ws.send("CONNECT\naccept-version:1.0,1.1,1.2\nheart-beat:0,0\n\n\x00")

        def _recv() -> str:
            data = ws.recv()
            return data if isinstance(data, str) else bytes(data).decode()

        while True:
            cmd, _, _ = _parse_stomp_frame(_recv())
            if cmd == "CONNECTED":
                break
            if cmd == "ERROR":
                sys.exit(f"STOMP error during connect: {cmd!r}")

        ws.send(
            "SUBSCRIBE\n"
            "id:sub-0\n"
            "destination:/miniSessions\n"
            "\n\x00"
        )

        while True:
            cmd, headers, body = _parse_stomp_frame(_recv())
            if cmd != "MESSAGE":
                continue
            data = json.loads(body)
            # Accept any MESSAGE whose payload is the session list.
            # The server sends one-shot push after SUBSCRIBE; guard against
            # the wrong type string causing an infinite loop that ends with
            # WebSocketConnectionClosedException on the next recv.
            payload = data.get("payload") if isinstance(data, dict) else data
            if not isinstance(payload, list):
                continue
            closed = [s for s in payload if s.get("status") == "CLOSED"]
            print(
                f"  WebSocket payload: {len(payload)} sessions total, "
                f"{len(closed)} CLOSED.",
                file=sys.stderr,
            )
            return closed
    finally:
        try:
            ws.close()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Bulk export helpers
# ---------------------------------------------------------------------------

def _bulk_export_sessions(
    http:     requests.Session,
    sessions: list[dict],
    sub_dir:  str,
    args:     argparse.Namespace,
) -> tuple[list[dict], int, int, int]:
    """Export a list of sessions into sub_dir; return (rows, done, skipped, errors)."""
    os.makedirs(sub_dir, exist_ok=True)
    all_rows: list[dict] = []
    done = skipped = errors = 0
    total = len(sessions)

    sessions_to_run: list[tuple[int, dict, str]] = []
    for idx, session in enumerate(sessions, 1):
        mid = session.get("miniSessionId", "")
        if not mid:
            continue
        out_base = os.path.join(sub_dir, mid)
        csv_file = out_base + ".csv"
        if args.skip_existing and os.path.exists(out_base + ".lin") and os.path.exists(csv_file):
            skipped += 1
            with open(csv_file, newline="", encoding="utf-8") as f:
                all_rows.extend(csv.DictReader(f))
            print(f"[{idx:>4}/{total}] SKIP  {mid}", file=sys.stderr)
            continue
        sessions_to_run.append((idx, session, out_base))

    session_workers = getattr(args, "session_workers", 1)

    def _run(t: tuple[int, dict, str]) -> tuple[str, list[dict]]:
        idx, session, out_base = t
        mid = session["miniSessionId"]
        print(f"[{idx:>4}/{total}] {mid}", file=sys.stderr)
        rows = _export_session(http, mid, session, args, output_base=out_base)
        return mid, rows

    with ThreadPoolExecutor(max_workers=session_workers) as pool:
        futures = {pool.submit(_run, t): t for t in sessions_to_run}
        for future in as_completed(futures):
            _, session, _ = futures[future]
            mid = session.get("miniSessionId", "")
            try:
                _, rows = future.result()
                all_rows.extend(rows)
                done += 1
            except Exception as exc:
                errors += 1
                print(f"  ERROR {mid}: {exc}", file=sys.stderr)

    return all_rows, done, skipped, errors


def export_bulk(args: argparse.Namespace) -> None:
    """Bulk export: archived sessions, closed (recent) sessions, or both."""
    out_dir     = args.out
    archive_dir = os.path.join(out_dir, "archive")
    recent_dir  = os.path.join(out_dir, "recent")
    csv_path    = os.path.join(out_dir, "lovebridge_full.csv")
    os.makedirs(out_dir, exist_ok=True)

    http = make_http()
    all_rows: list[dict] = []
    total_done = total_skipped = total_errors = 0

    if args.archive:
        print("Fetching archived sessions …", file=sys.stderr)
        raw = get_json(http, f"{BASE_URL}/api/archive/miniSessions")
        archived: list[dict] = [s for s in (raw or []) if s.get("status") == "ARCHIVED"]
        print(f"  {len(archived)} archived sessions found.", file=sys.stderr)
        if args.limit:
            archived = archived[: args.limit]
            print(f"  Limited to first {args.limit}.", file=sys.stderr)
        rows, done, skipped, errors = _bulk_export_sessions(http, archived, archive_dir, args)
        all_rows.extend(rows)
        total_done    += done
        total_skipped += skipped
        total_errors  += errors

    if args.recent:
        print("\nFetching closed sessions from WebSocket …", file=sys.stderr)
        try:
            closed = fetch_closed_sessions()
        except Exception as exc:
            print(f"  WARNING: WebSocket fetch failed ({exc}); skipping --recent phase.", file=sys.stderr)
            closed = []
        if args.limit:
            closed = closed[: args.limit]
            print(f"  Limited to first {args.limit}.", file=sys.stderr)
        rows, done, skipped, errors = _bulk_export_sessions(http, closed, recent_dir, args)
        all_rows.extend(rows)
        total_done    += done
        total_skipped += skipped
        total_errors  += errors

    print(f"\nWriting combined CSV …", file=sys.stderr)
    write_csv(all_rows, csv_path)
    print(f"  CSV : {csv_path!r}  ({len(all_rows)} rows)", file=sys.stderr)
    print(
        f"\nDone. exported={total_done}  skipped={total_skipped}  errors={total_errors}",
        file=sys.stderr,
    )

# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )

    p.add_argument(
        "url",
        nargs="?",
        help=(
            "Session URL (e.g. https://vugraph.lovebridge.com/screen/hkcba_132898_1_1) "
            "or any replay URL from the same session. "
            "Mutually exclusive with --archive/--recent."
        ),
    )
    p.add_argument(
        "--archive", "-a",
        action="store_true",
        help="Export all ARCHIVED sessions from the REST API",
    )
    p.add_argument(
        "--recent",
        action="store_true",
        help="Export all CLOSED sessions from the WebSocket feed",
    )
    p.add_argument(
        "--out", "-o",
        default="output",
        metavar="DIR",
        help="Base output directory (default: output). "
             "Bulk modes write to {DIR}/archive/ and {DIR}/recent/; "
             "combined CSV to {DIR}/lovebridge_full.csv.",
    )
    p.add_argument(
        "--limit", "-n",
        type=int, default=0, metavar="N",
        help="(bulk only) Stop after N sessions per source; 0 = no limit (default: 0)",
    )
    p.add_argument(
        "--skip-existing", "-s",
        action="store_true",
        help="(bulk only) Skip sessions whose .lin already exists in the output subdirectory",
    )
    p.add_argument(
        "--session-workers", "-W",
        type=int, default=1, metavar="N",
        help="(bulk only) Sessions to export concurrently (default: 1). "
             "Each session still uses --workers internally.",
    )
    p.add_argument(
        "--workers", "-w",
        type=int, default=5, metavar="N",
        help="Parallel HTTP workers per session (default: 5)",
    )
    p.add_argument(
        "--delay", "-d",
        type=float, default=0.2, metavar="SEC",
        help="Seconds to sleep after each fetch (default: 0.2)",
    )

    args = p.parse_args()
    if args.url and (args.archive or args.recent):
        p.error("Cannot combine a URL with --archive/--recent")
    if not args.url and not args.archive and not args.recent:
        # Default bulk mode: do both
        args.archive = True
        args.recent  = True
    return args


if __name__ == "__main__":
    _args = parse_args()
    if _args.url:
        export_event(_args)
    else:
        export_bulk(_args)
