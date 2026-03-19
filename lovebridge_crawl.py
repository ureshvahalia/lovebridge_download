#!/usr/bin/env python
"""
LoveBridge Vugraph Deal Crawler
================================
Crawls the archive at vugraph.lovebridge.com and produces a flat list of
every deal (board) with its full metadata hierarchy and a URL.

Data hierarchy on vugraph.lovebridge.com:
  Tournament
    └─ Event
         └─ Segment  (a block of sessions in a tournament phase)
              └─ Mini-Session  (a single scored session / flight)
                   └─ Board / Deal  (a specific set of hands)
                        └─ Board-at-table  (one NS/EW pair playing that deal)

Default mode  – one row per deal (session × board number).
Per-table mode – one row per board-at-table (session × board × NS/EW pairing),
                 including the actual contract, result, and score from that table.

Direct replay URLs have the form:
  https://vugraph.lovebridge.com/screen/{serverId}/{segmentId}
    ?screen=replay&ns={nsRegistrationId}&board={boardNumber}&round={roundNumber}
These are produced in --per-table mode as the "replay_url" column.

Usage examples
--------------
  # All deals (one row per session/board), output to CSV
  py lovebridge_crawl.py

  # Limit to 50 sessions (good for a quick test)
  py lovebridge_crawl.py --limit 50

  # Full per-table detail (larger output, slower — extra API call per board)
  py lovebridge_crawl.py --per-table

  # JSON-lines output
  py lovebridge_crawl.py --format jsonl --output deals.jsonl
"""

import requests
import csv
import json
import sys
import time
import argparse
import unicodedata
from concurrent.futures import ThreadPoolExecutor, as_completed

BASE_URL = "https://vugraph.lovebridge.com"

# ---------------------------------------------------------------------------
# HTTP helpers
# ---------------------------------------------------------------------------

def make_session() -> requests.Session:
    s = requests.Session()
    s.headers.update({
        "Accept": "application/json",
        "User-Agent": "Mozilla/5.0 (compatible; LoveBridgeCrawler/1.0; +research)",
    })
    return s


def safe_get(http: requests.Session, url: str, *, timeout: int = 30) -> list | dict | None:
    """GET url, return parsed JSON or None on 404/empty; raise on other errors."""
    try:
        resp = http.get(url, timeout=timeout)
        if resp.status_code == 404:
            return None
        resp.raise_for_status()
        text = resp.text.strip()
        if not text or text.startswith("<!"):
            return None
        return resp.json()
    except requests.RequestException as exc:
        raise RuntimeError(f"Request failed for {url}: {exc}") from exc


# ---------------------------------------------------------------------------
# API calls
# ---------------------------------------------------------------------------

def fetch_mini_sessions(http: requests.Session) -> list[dict]:
    """Return all mini-sessions from the archive."""
    data = safe_get(http, f"{BASE_URL}/api/archive/miniSessions")
    if not isinstance(data, list):
        raise ValueError(f"Unexpected response for miniSessions: {type(data)}")
    return data


def fetch_boards(http: requests.Session, mini_session_id: str) -> list[dict]:
    """Return all boards for a mini-session, or [] on 404."""
    data = safe_get(http, f"{BASE_URL}/api/archive/boards/{mini_session_id}")
    return data if isinstance(data, list) else []


def fetch_registrations(http: requests.Session, mini_session_id: str) -> list[dict]:
    """Return all pair/team registrations for a mini-session, or [] on 404."""
    data = safe_get(http, f"{BASE_URL}/api/archive/registrations/{mini_session_id}")
    return data if isinstance(data, list) else []


def fetch_pair_frequencies(
    http: requests.Session, mini_session_id: str, board_number: int
) -> list[dict]:
    """Return per-table play data for one board (which NS/EW pair, contract, result…)."""
    data = safe_get(
        http,
        f"{BASE_URL}/api/archive/pair-frequencies/{mini_session_id}/{board_number}",
    )
    return data if isinstance(data, list) else []


def fetch_team_frequencies(
    http: requests.Session, mini_session_id: str, board_number: int
) -> list[dict]:
    """Return per-match data for one board in a TEAM session.

    Each entry covers one match (HOME vs VISITING team) and contains
    openResult and closedResult sub-objects, each with contract, declarer,
    lead, result, score, and replay fields.  Lead is populated even when
    replay=False (i.e. full card-by-card play is not available).
    """
    data = safe_get(
        http,
        f"{BASE_URL}/api/archive/team-frequencies/{mini_session_id}/{board_number}",
    )
    return data if isinstance(data, list) else []


def fetch_watch(
    http: requests.Session, mini_session_id: str, ns: int, board_number: int
) -> list[dict]:
    """Return the event stream for one board played by a specific NS registration."""
    data = safe_get(
        http,
        f"{BASE_URL}/api/archive/watch/{mini_session_id}/{ns}/{board_number}",
    )
    return data if isinstance(data, list) else []


# ---------------------------------------------------------------------------
# URL builders
# ---------------------------------------------------------------------------

def session_url(mini_session_id: str) -> str:
    """URL to view the session screen (all boards accessible from here)."""
    return f"{BASE_URL}/screen/{mini_session_id}"


def board_round(board_number: int, session: dict) -> int:
    """Return the round number for a given board within a session.

    Boards are packed into rounds sequentially:
      round = firstRound + floor((board_number - firstBoard) / boardsPerRound)
    """
    first_board = session.get("firstBoard") or 1
    first_round = session.get("firstRound") or 1
    bpr = session.get("boardsPerRound") or 1
    return first_round + max(0, (board_number - first_board)) // bpr


def replay_url(session: dict, ns_id: int, board_number: int) -> str:
    """Direct URL to replay a specific board played by a specific NS pair.

    Format: /screen/{serverId}/{segmentId}
              ?screen=replay&ns={nsId}&board={boardNumber}&round={roundNumber}
    """
    server_id  = session["serverId"]
    segment_id = session["segmentId"]
    round_num  = board_round(board_number, session)
    return (
        f"{BASE_URL}/screen/{server_id}/{segment_id}"
        f"?screen=replay&ns={ns_id}&board={board_number}&round={round_num}"
    )


# ---------------------------------------------------------------------------
# Row builders
# ---------------------------------------------------------------------------

def clean_name(name: str) -> str:
    """Strip HTML entities and normalize to plain ASCII (drop accents/diacritics)."""
    name = name.replace("&nbsp;", " ").replace("\u00a0", " ")
    return unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode("ascii")


def session_meta(s: dict) -> dict[str, object]:
    """Extract session-level fields from a miniSession dict."""
    return {
        "tournament_id":    s.get("tournamentId"),
        "tournament_name":  s.get("tournamentName"),
        "event_id":         s.get("eventId"),
        "event_name":       s.get("eventName"),
        "segment_id":       s.get("segmentId"),
        "segment_name":     s.get("segmentName"),
        "mini_session_id":  s["miniSessionId"],
        "server_id":        s.get("serverId"),
        "session_number":   s.get("session"),
        "session_name":     s.get("name"),
        "session_type":     s.get("type"),       # PAIR | TEAM
        "calc_type":        s.get("calcType"),   # MP | IMP
        "arrange_type":     s.get("arrangeType"),
        "location":         s.get("location"),
        "start_date":       (s.get("startDateTime") or "")[:10],
        "start_datetime":   s.get("startDateTime"),
        "boards_per_round": s.get("boardsPerRound"),
        "number_of_rounds": s.get("numberOfRounds"),
    }


_SUPPRESS_NAMES = {"Session", "Results"}

def _make_match_name(session: dict, team1: str = "", team2: str = "") -> str:
    """Compose MatchName: event | segment | session-name [| team1 vs team2 (TEAM)]."""
    event_name = clean_name(session.get("eventName",  "") or "")
    segment    = clean_name(session.get("segmentName", "") or "")
    sess_name  = clean_name(session.get("name",        "") or "")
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


def board_rows_for_session(
    session: dict,
    boards: list[dict],
    reg_names: dict[int, str],
    board_freqs: dict[int, list[dict]] | None,
    *,
    per_table: bool,
    matches: list[dict] | None = None,
    team_freqs: dict[int, list[dict]] | None = None,
) -> list[dict]:
    """Build output rows for one session's boards.

    For PAIR sessions (per_table mode) board_freqs holds pair-frequencies data.
    For TEAM sessions (per_table mode) team_freqs holds team-frequencies data,
    which provides leads for all tables even when full replay is unavailable.
    """
    mid = session["miniSessionId"]
    smeta = session_meta(session)
    rows = []

    event_name_col = clean_name(session.get("tournamentName", "") or "")

    # ------------------------------------------------------------------
    # TEAM sessions in per-table mode: use team-frequencies directly.
    # Each entry covers one HOME vs VISITING match with openResult and
    # closedResult sub-objects (one per room/table).
    # We skip the match_list loop to avoid duplicating boards.
    # ------------------------------------------------------------------
    if per_table and team_freqs is not None:
        for board in boards:
            bn: int | None = board.get("boardNumber")
            if bn is None:
                continue
            base_board = {
                "EventName":     event_name_col,
                **smeta,
                "board_number":  bn,
                "dealer":        board.get("dealer"),
                "vulnerability": board.get("vulnerability"),
                "played":        board.get("played"),
                "session_url":   session_url(mid),
            }
            tfreqs_for_board = team_freqs.get(bn, [])
            if not tfreqs_for_board:
                # No team-frequency data for this board; emit a bare row.
                rows.append({**base_board, "MatchName": _make_match_name(session)})
                continue
            for tf_entry in tfreqs_for_board:
                home_id: int | None = tf_entry.get("registrations", {}).get("HOME")
                visiting_id: int | None = tf_entry.get("registrations", {}).get("VISITING")
                home_name    = reg_names.get(home_id, "") if home_id is not None else ""
                visiting_name = reg_names.get(visiting_id, "") if visiting_id is not None else ""
                match_name_col = _make_match_name(session, home_name, visiting_name)
                base = {**base_board, "MatchName": match_name_col}

                # Emit one row for the open room (HOME plays NS) and one for
                # the closed room (VISITING plays NS).
                for ns_id, ew_id, result_data, replay_flag in (
                    (home_id,     visiting_id, tf_entry.get("openResult",   {}), tf_entry.get("openReplay")),
                    (visiting_id, home_id,     tf_entry.get("closedResult", {}), tf_entry.get("closedReplay")),
                ):
                    score = result_data.get("score")
                    rows.append({
                        **base,
                        "ns_registration_id":   ns_id,
                        "ns_registration_name": reg_names.get(ns_id, "") if ns_id is not None else "",
                        "ew_registration_id":   ew_id,
                        "ew_registration_name": reg_names.get(ew_id, "") if ew_id is not None else "",
                        "declarer":    result_data.get("decl"),
                        "contract":    result_data.get("contract"),
                        "lead":        result_data.get("lead"),
                        "result":      result_data.get("result"),
                        "ns_score":    score,
                        "ew_score":    (-score) if score is not None else None,
                        "ns_points":   None,
                        "ew_points":   None,
                        "replay_available": replay_flag,
                        "replay_url":  replay_url(session, ns_id, bn) if ns_id else "",
                    })
        return rows

    # ------------------------------------------------------------------
    # PAIR sessions (and TEAM sessions without per-table data).
    # For TEAM sessions iterate once per match; for all other types once
    # with no team names (matches list is empty or absent).
    # ------------------------------------------------------------------
    match_list: list[dict] = matches if matches else [{}]

    for match in match_list:
        team1 = match.get("team1", "")
        team2 = match.get("team2", "")
        match_name_col = _make_match_name(session, team1, team2)

        for board in boards:
            bn = board.get("boardNumber")
            if bn is None:
                continue
            base = {
                "EventName":     event_name_col,
                "MatchName":     match_name_col,
                **smeta,
                "board_number":  bn,
                "dealer":        board.get("dealer"),
                "vulnerability": board.get("vulnerability"),
                "played":        board.get("played"),
                "session_url":   session_url(mid),
            }

            if per_table and board_freqs is not None:
                freqs_for_board = board_freqs.get(bn, [])
                if freqs_for_board:
                    # Standard path: pair-frequencies data present (pair/howell events).
                    for freq in freqs_for_board:
                        regs = freq.get("registrations", {})
                        ns_id: int | None = regs.get("N-S")
                        ew_id: int | None = regs.get("E-W")
                        scores = freq.get("scores", {})
                        points = freq.get("points", {})
                        rows.append({
                            **base,
                            "ns_registration_id":   ns_id,
                            "ns_registration_name": reg_names.get(ns_id, "") if ns_id is not None else "",
                            "ew_registration_id":   ew_id,
                            "ew_registration_name": reg_names.get(ew_id, "") if ew_id is not None else "",
                            "declarer":    freq.get("declarer"),
                            "contract":    freq.get("contract"),
                            "lead":        freq.get("lead"),
                            "result":      freq.get("result"),
                            "ns_score":    scores.get("N-S"),
                            "ew_score":    scores.get("E-W"),
                            "ns_points":   points.get("N-S"),
                            "ew_points":   points.get("E-W"),
                            "replay_available": freq.get("replay"),
                            "replay_url":  replay_url(session, ns_id, bn) if ns_id else "",
                        })
                elif match:
                    # TEAM event fallback (team-frequencies unavailable).
                    # Emit one row per match per board with nulls for play fields.
                    ns_id = match.get("ns_reg_id")
                    ew_id = match.get("ew_reg_id")
                    rows.append({
                        **base,
                        "ns_registration_id":   ns_id,
                        "ns_registration_name": team1,
                        "ew_registration_id":   ew_id,
                        "ew_registration_name": team2,
                        "declarer":             None,
                        "contract":             None,
                        "lead":                 None,
                        "result":               None,
                        "ns_score":             None,
                        "ew_score":             None,
                        "ns_points":            None,
                        "ew_points":            None,
                        "replay_available":     None,
                        "replay_url":           replay_url(session, ns_id, bn) if ns_id else "",
                    })
            else:
                rows.append(base)

    return rows


# ---------------------------------------------------------------------------
# Writer helpers
# ---------------------------------------------------------------------------

def write_csv(rows: list[dict], path: str) -> None:
    if not rows:
        return
    with open(path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=list(rows[0].keys()))
        writer.writeheader()
        writer.writerows(rows)


def write_jsonl(rows: list[dict], path: str) -> None:
    with open(path, "w", encoding="utf-8") as f:
        for row in rows:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")


# ---------------------------------------------------------------------------
# Main crawl
# ---------------------------------------------------------------------------

def crawl(args: argparse.Namespace) -> None:
    http = make_session()

    # ── 1. Fetch all mini-sessions ──────────────────────────────────────────
    print("Fetching mini-sessions …", file=sys.stderr)
    all_sessions = fetch_mini_sessions(http)
    archived = [s for s in all_sessions if s.get("status") == "ARCHIVED"]
    print(
        f"  Total sessions in archive: {len(all_sessions)}, "
        f"archived: {len(archived)}",
        file=sys.stderr,
    )

    if args.limit:
        archived = archived[: args.limit]
        print(f"  Limited to first {len(archived)} sessions.", file=sys.stderr)

    # ── 2. Fetch boards (+ pair-frequencies in per-table mode) in parallel ──
    all_rows: list[dict] = []
    errors: list[str] = []
    done = 0

    def process_session(
        session: dict,
    ) -> tuple[dict, list[dict], dict[int, str], dict[int, list[dict]] | None, list[dict], dict[int, list[dict]] | None]:
        mid = session["miniSessionId"]
        boards = fetch_boards(http, mid)

        # Always fetch registrations — needed for per-table pair name lookups
        regs = fetch_registrations(http, mid)
        reg_names: dict[int, str] = {
            r["registrationId"]: clean_name(r.get("name", ""))
            for r in regs
        }

        # For TEAM events, enumerate every distinct match played in this mini-session
        # by probing each registration ID.  Only the NS team's ID returns a non-empty
        # watch stream; that stream's FULL event carries tmDto with both short team
        # names and both registration IDs.  A single mini-session may contain multiple
        # simultaneous matches (e.g. a Swiss Teams round with 8 tables).
        matches: list[dict] = []
        if session.get("type") == "TEAM" and boards and reg_names:
            first_bn = min((b["boardNumber"] for b in boards if b.get("boardNumber")), default=None)
            if first_bn is not None:
                reg_id_list = sorted(reg_names.keys())

                def _probe_watch(try_reg_id: int) -> tuple[int, list[dict]]:
                    return try_reg_id, fetch_watch(http, mid, try_reg_id, first_bn)

                probe_workers = min(len(reg_id_list), args.workers)
                with ThreadPoolExecutor(max_workers=probe_workers) as probe_pool:
                    probe_results = list(probe_pool.map(_probe_watch, reg_id_list))

                seen_pairs: set[tuple[int, int]] = set()
                for try_reg_id, events in probe_results:
                    full_evt = next((e["payload"] for e in events if e["tt"] == "FULL"), {})
                    tm       = full_evt.get("tmDto", {})
                    hteam    = tm.get("hteam", {})
                    vteam    = tm.get("vteam", {})
                    h_id = hteam.get("registrationId") if hteam else None
                    v_id = vteam.get("registrationId") if vteam else None
                    if h_id and v_id:
                        pair_key = (min(h_id, v_id), max(h_id, v_id))
                        if pair_key not in seen_pairs:
                            seen_pairs.add(pair_key)
                            ns_id = h_id if h_id == try_reg_id else v_id
                            ew_id = v_id if h_id == try_reg_id else h_id
                            matches.append({
                                "ns_reg_id": ns_id,
                                "ew_reg_id": ew_id,
                                "team1": clean_name(str(hteam.get("name", ""))),
                                "team2": clean_name(str(vteam.get("name", ""))),
                            })

        board_freqs: dict[int, list[dict]] | None = None
        team_freqs: dict[int, list[dict]] | None = None
        if args.per_table:
            if session.get("type") == "TEAM":
                # TEAM sessions: use team-frequencies which provides leads
                # for all tables even when full replay is unavailable.
                team_freqs = {}
                for board in boards:
                    bn = board["boardNumber"]
                    team_freqs[bn] = fetch_team_frequencies(http, mid, bn)
            else:
                # PAIR/other sessions: use pair-frequencies per board.
                board_freqs = {}
                for board in boards:
                    bn = board["boardNumber"]
                    board_freqs[bn] = fetch_pair_frequencies(http, mid, bn)

        if args.delay:
            time.sleep(args.delay)

        return session, boards, reg_names, board_freqs, matches, team_freqs

    mode_label = "+ frequencies " if args.per_table else ""
    print(
        f"\nFetching boards {mode_label}for {len(archived)} sessions "
        f"(workers={args.workers}, delay={args.delay}s) …\n",
        file=sys.stderr,
    )

    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        futures = {pool.submit(process_session, s): s for s in archived}
        for future in as_completed(futures):
            session = futures[future]
            mid = session["miniSessionId"]
            try:
                session, boards, reg_names, board_freqs, matches, team_freqs = future.result()
                rows = board_rows_for_session(
                    session, boards, reg_names, board_freqs,
                    per_table=args.per_table,
                    matches=matches,
                    team_freqs=team_freqs,
                )
                all_rows.extend(rows)
                done += 1

                extra = ""
                if board_freqs is not None:
                    total_freqs = sum(len(v) for v in board_freqs.values())
                    extra = f"  table_plays={total_freqs:>4}"
                elif team_freqs is not None:
                    total_tfreqs = sum(len(v) for v in team_freqs.values())
                    extra = f"  team_tables={total_tfreqs:>4}"
                print(
                    f"  [{done:>4}/{len(archived)}] {mid:40s} "
                    f"boards={len(boards):>3}  regs={len(reg_names):>3}  matches={len(matches):>2}{extra}",
                    file=sys.stderr,
                )
            except Exception as exc:
                errors.append(f"{mid}: {exc}")
                done += 1
                print(f"  [{done:>4}/{len(archived)}] ERROR {mid}: {exc}", file=sys.stderr)

    if errors:
        print(f"\n{len(errors)} session(s) had errors:", file=sys.stderr)
        for e in errors:
            print(f"  {e}", file=sys.stderr)

    # ── 3. Sort and write output ────────────────────────────────────────────
    all_rows.sort(
        key=lambda r: (
            r.get("tournament_name") or "",
            r.get("event_name") or "",
            r.get("start_datetime") or "",
            r.get("board_number") or 0,
            r.get("ns_registration_id") or 0,
        )
    )

    if not all_rows:
        print("\nNo deals found.", file=sys.stderr)
        return

    out = args.output
    fmt = args.format.lower()

    if fmt == "csv":
        write_csv(all_rows, out)
    elif fmt == "jsonl":
        write_jsonl(all_rows, out)
    else:
        raise ValueError(f"Unknown format: {fmt!r}")

    print(
        f"\nWrote {len(all_rows):,} rows to {out!r}  (format={fmt})",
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
        "--output", "-o",
        default="lovebridge_deals.csv",
        help="Output file path (default: lovebridge_deals.csv)",
    )
    p.add_argument(
        "--format", "-f",
        choices=["csv", "jsonl"],
        default="csv",
        help="Output format: csv or jsonl (default: csv)",
    )
    p.add_argument(
        "--limit", "-n",
        type=int,
        default=None,
        metavar="N",
        help="Stop after processing N sessions (useful for testing)",
    )
    p.add_argument(
        "--per-table",
        action="store_true",
        help=(
            "Emit one row per board-at-table (session × board × NS/EW pairing). "
            "Fetches pair-frequencies for each board, giving the actual contract, "
            "result, and score at each table. Slower and produces larger output."
        ),
    )
    p.add_argument(
        "--workers", "-w",
        type=int,
        default=5,
        metavar="N",
        help="Parallel HTTP workers (default: 5)",
    )
    p.add_argument(
        "--delay", "-d",
        type=float,
        default=0.2,
        metavar="SEC",
        help="Seconds to sleep after each session fetch (default: 0.2)",
    )
    return p.parse_args()


if __name__ == "__main__":
    crawl(parse_args())
