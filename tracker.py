#!/usr/bin/env python3
"""governance-tracker: CLI tool for tracking DAO governance proposals across major protocols.

Fetches proposals from Snapshot GraphQL API and Tally API, displays them in rich terminal tables,
and supports JSON/CSV export. No API key needed for Snapshot (public GraphQL endpoint).
"""

import argparse
import csv
import hashlib
import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import requests
from rich.console import Console
from rich.panel import Panel
from rich.table import Table
from rich.text import Text
from rich import box

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

SNAPSHOT_URL = "https://hub.snapshot.org/graphql"
TALLY_URL = "https://api.tally.org/query"

# Snapshot space IDs for tracked DAOs
DAO_SPACES: Dict[str, str] = {
    "uniswap": "uniswapgovernance.eth",
    "aave": "aavedao.eth",
    "ens": "ens.eth",
    "gitcoin": "gitcoindao.eth",
    "compound": "comp-vote.eth",
    "maker": "safe.eth",
    "lido": "lido-snapshot.eth",
    "optimism": "opcollective.eth",
    "arbitrum": "arbitrumfoundation.eth",
    "curve": "curve.eth",
}

# Reverse lookup: space id -> friendly name
SPACE_TO_NAME: Dict[str, str] = {v: k for k, v in DAO_SPACES.items()}

CACHE_DIR = Path.home() / ".governance-tracker-cache"
CACHE_TTL = 300  # seconds

RATE_LIMIT_DELAY = 0.5  # seconds between requests (2 req/s)
MAX_RETRIES = 3
RETRY_BACKOFF = 2  # seconds, doubles on each retry

console = Console()

# ---------------------------------------------------------------------------
# Rate limiter
# ---------------------------------------------------------------------------

_last_request_time: float = 0.0


def _rate_limit() -> None:
    """Sleep if needed to respect rate limit."""
    global _last_request_time
    elapsed = time.time() - _last_request_time
    if elapsed < RATE_LIMIT_DELAY:
        time.sleep(RATE_LIMIT_DELAY - elapsed)
    _last_request_time = time.time()


# ---------------------------------------------------------------------------
# Cache helpers
# ---------------------------------------------------------------------------


def _cache_key(url: str, payload: Any) -> str:
    """Build a deterministic cache key from url + payload."""
    raw = json.dumps({"url": url, "payload": payload}, sort_keys=True)
    return hashlib.sha256(raw.encode()).hexdigest()


def _cache_get(key: str, no_cache: bool = False) -> Optional[Any]:
    """Return cached value if fresh, else None."""
    if no_cache:
        return None
    path = CACHE_DIR / f"{key}.json"
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text())
        if time.time() - data.get("ts", 0) > CACHE_TTL:
            return None
        return data.get("value")
    except (json.JSONDecodeError, OSError):
        return None


def _cache_set(key: str, value: Any) -> None:
    """Write value to cache."""
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    path = CACHE_DIR / f"{key}.json"
    path.write_text(json.dumps({"ts": time.time(), "value": value}))


# ---------------------------------------------------------------------------
# HTTP helpers
# ---------------------------------------------------------------------------


def _post_json(
    url: str,
    payload: dict,
    headers: Optional[dict] = None,
    no_cache: bool = False,
    verbose: bool = False,
) -> Any:
    """POST JSON with rate limiting, caching, and retry."""
    ck = _cache_key(url, payload)
    cached = _cache_get(ck, no_cache)
    if cached is not None:
        if verbose:
            console.print("[dim]Cache hit[/dim]")
        return cached

    _headers = {"Content-Type": "application/json"}
    if headers:
        _headers.update(headers)

    last_err: Optional[Exception] = None
    for attempt in range(MAX_RETRIES):
        _rate_limit()
        try:
            if verbose:
                console.print(f"[dim]POST {url} (attempt {attempt+1})[/dim]")
            resp = requests.post(url, json=payload, headers=_headers, timeout=30)
            resp.raise_for_status()
            data = resp.json()
            _cache_set(ck, data)
            return data
        except requests.RequestException as exc:
            last_err = exc
            wait = RETRY_BACKOFF * (2 ** attempt)
            if verbose:
                console.print(f"[yellow]Request failed: {exc}. Retrying in {wait}s...[/yellow]")
            time.sleep(wait)

    raise RuntimeError(f"Request to {url} failed after {MAX_RETRIES} attempts: {last_err}")


def _snapshot_query(query: str, variables: dict, no_cache: bool = False, verbose: bool = False) -> dict:
    """Execute a Snapshot GraphQL query."""
    return _post_json(
        SNAPSHOT_URL,
        {"query": query, "variables": variables},
        no_cache=no_cache,
        verbose=verbose,
    )


# ---------------------------------------------------------------------------
# Snapshot queries
# ---------------------------------------------------------------------------


def fetch_proposals(
    spaces: List[str],
    limit: int = 20,
    state: Optional[str] = None,
    no_cache: bool = False,
    verbose: bool = False,
) -> List[dict]:
    """Fetch proposals from Snapshot for given spaces.

    Args:
        spaces: List of Snapshot space IDs.
        limit: Max proposals to fetch.
        state: Filter by state (active, closed, pending, all).
        no_cache: Bypass cache.
        verbose: Debug output.

    Returns:
        List of proposal dicts from Snapshot API.
    """
    where: dict = {"space_in": spaces}
    if state and state != "all":
        where["state"] = state

    query = """
    query Proposals($where: ProposalWhere, $orderBy: String, $orderDirection: OrderDirection, $first: Int) {
      proposals(where: $where, orderBy: $orderBy, orderDirection: $orderDirection, first: $first) {
        id
        title
        state
        created
        start
        end
        scores
        scores_total
        votes
        choices
        space {
          id
          name
        }
      }
    }
    """
    variables = {
        "where": where,
        "orderBy": "created",
        "orderDirection": "desc",
        "first": min(limit, 1000),
    }
    result = _snapshot_query(query, variables, no_cache=no_cache, verbose=verbose)
    return result.get("data", {}).get("proposals", [])


def fetch_votes(proposal_id: str, limit: int = 50, no_cache: bool = False, verbose: bool = False) -> List[dict]:
    """Fetch votes for a specific proposal.

    Args:
        proposal_id: Snapshot proposal ID.
        limit: Max votes to return.
        no_cache: Bypass cache.
        verbose: Debug output.

    Returns:
        List of vote dicts.
    """
    query = """
    query Votes($where: VoteWhere, $orderBy: String, $orderDirection: OrderDirection, $first: Int) {
      votes(where: $where, orderBy: $orderBy, orderDirection: $orderDirection, first: $first) {
        voter
        vp
        choice
        created
      }
    }
    """
    variables = {
        "where": {"proposal": proposal_id},
        "orderBy": "vp",
        "orderDirection": "desc",
        "first": min(limit, 1000),
    }
    result = _snapshot_query(query, variables, no_cache=no_cache, verbose=verbose)
    return result.get("data", {}).get("votes", [])


def fetch_spaces(space_ids: List[str], no_cache: bool = False, verbose: bool = False) -> List[dict]:
    """Fetch space metadata from Snapshot.

    Args:
        space_ids: List of Snapshot space IDs.
        no_cache: Bypass cache.
        verbose: Debug output.

    Returns:
        List of space info dicts.
    """
    query = """
    query Spaces($where: SpaceWhere) {
      spaces(where: $where, first: 100) {
        id
        name
        followersCount
        proposalsCount
      }
    }
    """
    result = _snapshot_query(query, {"where": {"id_in": space_ids}}, no_cache=no_cache, verbose=verbose)
    return result.get("data", {}).get("spaces", [])


# ---------------------------------------------------------------------------
# Display helpers
# ---------------------------------------------------------------------------


def _ts_to_str(ts: Optional[int]) -> str:
    """Convert unix timestamp to human-readable string."""
    if not ts:
        return "N/A"
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def _short_addr(addr: str) -> str:
    """Shorten an Ethereum address."""
    if len(addr) > 10:
        return addr[:6] + "..." + addr[-4:]
    return addr


def _friendly_space(space_id: str) -> str:
    """Get friendly DAO name from space ID."""
    return SPACE_TO_NAME.get(space_id, space_id)


def _state_color(state: str) -> str:
    """Return rich color markup for proposal state."""
    mapping = {"active": "green", "closed": "red", "pending": "yellow"}
    color = mapping.get(state.lower(), "white")
    return f"[{color}]{state}[/{color}]"


def _sort_key(sort_by: str) -> callable:
    """Return a sort key function for proposals."""
    if sort_by == "votes":
        return lambda p: p.get("votes") or 0
    if sort_by == "score":
        return lambda p: p.get("scores_total") or 0
    return lambda p: p.get("created") or 0


def build_proposals_table(proposals: List[dict], title: str = "Proposals") -> Table:
    """Build a rich Table of proposals.

    Args:
        proposals: List of proposal dicts from Snapshot.
        title: Table title.

    Returns:
        Rich Table ready for console.print().
    """
    table = Table(title=title, box=box.ROUNDED, show_lines=False, expand=True)
    table.add_column("#", style="dim", width=4)
    table.add_column("DAO", style="cyan", width=12)
    table.add_column("Title", max_width=50)
    table.add_column("State", width=10)
    table.add_column("Votes", justify="right", width=8)
    table.add_column("Score", justify="right", width=14)
    table.add_column("Created", width=18)

    for i, p in enumerate(proposals, 1):
        space_id = (p.get("space") or {}).get("id", "")
        dao = _friendly_space(space_id)
        state = _state_color(p.get("state", "?"))
        votes = str(p.get("votes") or 0)
        score_total = p.get("scores_total") or 0
        score_str = f"{score_total:,.2f}" if score_total else "0"
        created = _ts_to_str(p.get("created"))
        title_text = p.get("title", "Untitled")
        if len(title_text) > 48:
            title_text = title_text[:48] + "..."
        table.add_row(str(i), dao, title_text, state, votes, score_str, created)

    return table


def build_voters_table(votes: List[dict], proposal_id: str) -> Table:
    """Build a rich Table of voters.

    Args:
        votes: List of vote dicts.
        proposal_id: Proposal ID for the title.

    Returns:
        Rich Table.
    """
    table = Table(title=f"Top Voters - {proposal_id[:16]}...", box=box.ROUNDED, show_lines=False, expand=True)
    table.add_column("#", style="dim", width=4)
    table.add_column("Voter", style="cyan", width=18)
    table.add_column("Voting Power", justify="right", width=18)
    table.add_column("Choice", max_width=40)
    table.add_column("Voted At", width=18)

    for i, v in enumerate(votes, 1):
        voter = _short_addr(v.get("voter", "0x???"))
        vp = v.get("vp") or 0
        vp_str = f"{vp:,.2f}"
        choice_raw = v.get("choice")
        # Snapshot choices can be int, list of ints, or string
        if isinstance(choice_raw, list):
            choice = ", ".join(str(c) for c in choice_raw)
        else:
            choice = str(choice_raw) if choice_raw is not None else "N/A"
        voted_at = _ts_to_str(v.get("created"))
        table.add_row(str(i), voter, vp_str, choice, voted_at)

    return table


def build_spaces_table(spaces: List[dict], title: str = "DAO Comparison") -> Table:
    """Build a rich Table of space/DAO stats.

    Args:
        spaces: List of space dicts from Snapshot.
        title: Table title.

    Returns:
        Rich Table.
    """
    table = Table(title=title, box=box.ROUNDED, show_lines=False, expand=True)
    table.add_column("DAO", style="cyan", width=16)
    table.add_column("Space ID", style="dim", width=28)
    table.add_column("Members", justify="right", width=12)
    table.add_column("Proposals", justify="right", width=12)

    for s in spaces:
        sid = s.get("id", "")
        name = _friendly_space(sid) or s.get("name", sid)
        members = str(s.get("followersCount") or 0)
        proposals = str(s.get("proposalsCount") or 0)
        table.add_row(name, sid, members, proposals)

    return table


def build_dao_stats_panel(space_info: Optional[dict], proposals: List[dict], dao_name: str) -> Panel:
    """Build a rich Panel with DAO statistics.

    Args:
        space_info: Space metadata dict (may be None).
        proposals: List of proposals for the DAO.
        dao_name: Friendly DAO name.

    Returns:
        Rich Panel.
    """
    total = len(proposals)
    active = sum(1 for p in proposals if (p.get("state") or "").lower() == "active")
    closed = sum(1 for p in proposals if (p.get("state") or "").lower() == "closed")
    # Pass rate: proposals with state 'closed' that had majority yes (simplified)
    passed = 0
    for p in proposals:
        if (p.get("state") or "").lower() == "closed":
            scores = p.get("scores") or []
            if scores and len(scores) >= 2:
                if scores[0] > scores[1]:
                    passed += 1
            elif scores and len(scores) == 1 and scores[0] > 0:
                passed += 1
    pass_rate = (passed / closed * 100) if closed > 0 else 0.0

    total_votes = sum(p.get("votes") or 0 for p in proposals)
    total_score = sum(p.get("scores_total") or 0 for p in proposals)

    members = (space_info or {}).get("followersCount") or "N/A"
    proposals_count = (space_info or {}).get("proposalsCount") or total

    lines = [
        f"[bold cyan]{dao_name}[/bold cyan]",
        "",
        f"  Total Proposals:    {proposals_count}",
        f"  Active:             {active}",
        f"  Closed:             {closed}",
        f"  Pass Rate:          {pass_rate:.1f}%",
        f"  Total Votes Cast:   {total_votes:,}",
        f"  Total Voting Score: {total_score:,.2f}",
        f"  Members:            {members}",
    ]
    return Panel(chr(10).join(lines), title="DAO Statistics", box=box.ROUNDED)


def build_proposal_detail_panel(proposal: dict, votes: List[dict]) -> Panel:
    """Build a detailed panel for a single proposal with voting breakdown.

    Args:
        proposal: Proposal dict.
        votes: List of vote dicts.

    Returns:
        Rich Panel.
    """
    title = proposal.get("title", "Untitled")
    state = proposal.get("state", "?")
    space_id = (proposal.get("space") or {}).get("id", "")
    dao = _friendly_space(space_id)
    created = _ts_to_str(proposal.get("created"))
    start = _ts_to_str(proposal.get("start"))
    end = _ts_to_str(proposal.get("end"))
    votes_count = proposal.get("votes") or 0
    score_total = proposal.get("scores_total") or 0
    choices = proposal.get("choices") or []
    scores = proposal.get("scores") or []

    lines = [
        f"[bold]{title}[/bold]",
        f"DAO: {dao}  |  State: {_state_color(state)}  |  ID: {proposal.get('id', 'N/A')}",
        "",
        f"  Created:  {created}",
        f"  Start:    {start}",
        f"  End:      {end}",
        f"  Votes:    {votes_count:,}",
        f"  Score:    {score_total:,.2f}",
        "",
        "[bold]Voting Breakdown:[/bold]",
    ]

    for idx, choice in enumerate(choices):
        score = scores[idx] if idx < len(scores) else 0
        pct = (score / score_total * 100) if score_total > 0 else 0
        bar_len = int(pct / 2)
        bar = "#" * bar_len
        lines.append(f"  {choice:30s}  {score:>14,.2f}  ({pct:5.1f}%)  {bar}")

    if votes:
        lines.append("")
        lines.append("[bold]Top 5 Voters:[/bold]")
        for v in votes[:5]:
            voter = _short_addr(v.get("voter", ""))
            vp = v.get("vp") or 0
            lines.append(f"  {voter}  -  {vp:,.2f} VP")

    return Panel(chr(10).join(lines), title="Proposal Detail", box=box.ROUNDED)


# ---------------------------------------------------------------------------
# Export helpers
# ---------------------------------------------------------------------------


def export_json(data: Any, filepath: str) -> None:
    """Write data as JSON to file.

    Args:
        data: Serializable Python object.
        filepath: Output file path.
    """
    with open(filepath, "w") as f:
        json.dump(data, f, indent=2, default=str)
    console.print(f"[green]Exported JSON to {filepath}[/green]")


def export_csv(rows: List[dict], filepath: str) -> None:
    """Write list of dicts as CSV.

    Args:
        rows: List of dicts (all keys used as columns).
        filepath: Output file path.
    """
    if not rows:
        console.print("[yellow]No data to export.[/yellow]")
        return
    keys = list(rows[0].keys())
    with open(filepath, "w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=keys, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)
    console.print(f"[green]Exported CSV to {filepath}[/green]")


def flatten_proposal(p: dict) -> dict:
    """Flatten a proposal dict for CSV export.

    Args:
        p: Proposal dict from Snapshot.

    Returns:
        Flat dict with scalar values only.
    """
    space = p.get("space") or {}
    return {
        "id": p.get("id"),
        "title": p.get("title"),
        "state": p.get("state"),
        "dao": _friendly_space(space.get("id", "")),
        "space_id": space.get("id"),
        "votes": p.get("votes"),
        "scores_total": p.get("scores_total"),
        "created": _ts_to_str(p.get("created")),
        "start": _ts_to_str(p.get("start")),
        "end": _ts_to_str(p.get("end")),
    }


def flatten_vote(v: dict) -> dict:
    """Flatten a vote dict for CSV export."""
    choice = v.get("choice")
    if isinstance(choice, list):
        choice = ", ".join(str(c) for c in choice)
    return {
        "voter": v.get("voter"),
        "vp": v.get("vp"),
        "choice": choice,
        "created": _ts_to_str(v.get("created")),
    }


# ---------------------------------------------------------------------------
# CLI subcommand handlers
# ---------------------------------------------------------------------------


def cmd_proposals(args: argparse.Namespace) -> None:
    """Handle 'proposals' subcommand.

    Fetches and displays proposals from tracked DAOs with optional filtering and sorting.
    """
    if args.daos:
        dao_names = [d.strip().lower() for d in args.daos.split(",")]
        spaces = [DAO_SPACES[n] for n in dao_names if n in DAO_SPACES]
        if not spaces:
            console.print("[red]No valid DAO names. Use: " + ", ".join(DAO_SPACES.keys()) + "[/red]")
            return
    else:
        spaces = list(DAO_SPACES.values())

    state = args.state if args.state != "all" else None

    console.print(f"[dim]Fetching proposals from {len(spaces)} DAO(s)...[/dim]")

    try:
        proposals = fetch_proposals(
            spaces,
            limit=args.limit,
            state=state,
            no_cache=args.no_cache,
            verbose=args.verbose,
        )
    except RuntimeError as exc:
        console.print(f"[red]Error fetching proposals: {exc}[/red]")
        return

    if not proposals:
        console.print("[yellow]No proposals found.[/yellow]")
        return

    proposals.sort(key=_sort_key(args.sort), reverse=True)

    table = build_proposals_table(proposals, title=f"Governance Proposals ({len(proposals)})")
    console.print(table)

    # Export
    if args.json:
        export_json(proposals, args.json)
    if args.csv:
        flat = [flatten_proposal(p) for p in proposals]
        export_csv(flat, args.csv)


def cmd_search(args: argparse.Namespace) -> None:
    """Handle 'search' subcommand.

    Searches proposals by keyword across tracked DAOs.
    """
    keyword = args.keyword.lower()

    if args.daos:
        dao_names = [d.strip().lower() for d in args.daos.split(",")]
        spaces = [DAO_SPACES[n] for n in dao_names if n in DAO_SPACES]
    else:
        spaces = list(DAO_SPACES.values())

    console.print(f'[dim]Searching for "{args.keyword}" across {len(spaces)} DAO(s)...[/dim]')

    try:
        proposals = fetch_proposals(
            spaces,
            limit=args.limit,
            state=None,
            no_cache=args.no_cache,
            verbose=args.verbose,
        )
    except RuntimeError as exc:
        console.print(f"[red]Error fetching proposals: {exc}[/red]")
        return

    matched = [p for p in proposals if keyword in (p.get("title") or "").lower()]

    if not matched:
        console.print(f'[yellow]No proposals matching "{args.keyword}" found.[/yellow]')
        return

    table = build_proposals_table(matched, title=f'Search: "{args.keyword}" ({len(matched)} results)')
    console.print(table)

    if args.json:
        export_json(matched, args.json)
    if args.csv:
        flat = [flatten_proposal(p) for p in matched]
        export_csv(flat, args.csv)


def cmd_dao(args: argparse.Namespace) -> None:
    """Handle 'dao' subcommand.

    Shows proposal statistics for a specific DAO.
    """
    dao_name = args.dao_name.lower()
    if dao_name not in DAO_SPACES:
        console.print(f"[red]Unknown DAO: {dao_name}. Available: {', '.join(DAO_SPACES.keys())}[/red]")
        return

    space_id = DAO_SPACES[dao_name]
    console.print(f"[dim]Fetching stats for {dao_name} ({space_id})...[/dim]")

    try:
        spaces_info = fetch_spaces([space_id], no_cache=args.no_cache, verbose=args.verbose)
        proposals = fetch_proposals(
            [space_id],
            limit=args.limit,
            state=None,
            no_cache=args.no_cache,
            verbose=args.verbose,
        )
    except RuntimeError as exc:
        console.print(f"[red]Error: {exc}[/red]")
        return

    space_info = spaces_info[0] if spaces_info else None
    panel = build_dao_stats_panel(space_info, proposals, dao_name)
    console.print(panel)

    if proposals:
        console.print()
        table = build_proposals_table(proposals[:20], title=f"Recent Proposals - {dao_name}")
        console.print(table)

    if args.json:
        data = {
            "dao": dao_name,
            "space_id": space_id,
            "space_info": space_info,
            "proposals": proposals,
        }
        export_json(data, args.json)


def cmd_voters(args: argparse.Namespace) -> None:
    """Handle 'voters' subcommand.

    Shows top voters for a specific proposal.
    """
    proposal_id = args.proposal_id
    console.print(f"[dim]Fetching voters for proposal {proposal_id[:20]}...[/dim]")

    try:
        votes = fetch_votes(proposal_id, limit=args.limit, no_cache=args.no_cache, verbose=args.verbose)
    except RuntimeError as exc:
        console.print(f"[red]Error: {exc}[/red]")
        return

    if not votes:
        console.print("[yellow]No votes found for this proposal.[/yellow]")
        return

    table = build_voters_table(votes, proposal_id)
    console.print(table)

    total_vp = sum(v.get("vp") or 0 for v in votes)
    console.print(f"\n[bold]Total VP shown:[/bold] {total_vp:,.2f} across {len(votes)} voters")

    if args.json:
        export_json(votes, args.json)
    if args.csv:
        flat = [flatten_vote(v) for v in votes]
        export_csv(flat, args.csv)


def cmd_compare(args: argparse.Namespace) -> None:
    """Handle 'compare' subcommand.

    Compares governance activity across DAOs.
    """
    if args.daos:
        dao_names = [d.strip().lower() for d in args.daos.split(",")]
        spaces = [DAO_SPACES[n] for n in dao_names if n in DAO_SPACES]
        if not spaces:
            console.print("[red]No valid DAO names.[/red]")
            return
    else:
        spaces = list(DAO_SPACES.values())

    console.print(f"[dim]Comparing {len(spaces)} DAO(s)...[/dim]")

    try:
        spaces_info = fetch_spaces(spaces, no_cache=args.no_cache, verbose=args.verbose)
    except RuntimeError as exc:
        console.print(f"[red]Error: {exc}[/red]")
        return

    if not spaces_info:
        console.print("[yellow]No space info returned.[/yellow]")
        return

    table = build_spaces_table(spaces_info)
    console.print(table)

    # Per-DAO summary with recent proposal counts
    summary_table = Table(title="Recent Activity (last 20 proposals each)", box=box.ROUNDED, show_lines=False, expand=True)
    summary_table.add_column("DAO", style="cyan", width=16)
    summary_table.add_column("Active", justify="right", width=8)
    summary_table.add_column("Closed", justify="right", width=8)
    summary_table.add_column("Total Votes", justify="right", width=14)
    summary_table.add_column("Avg Score", justify="right", width=14)

    for space in spaces_info:
        sid = space.get("id", "")
        try:
            proposals = fetch_proposals([sid], limit=20, no_cache=args.no_cache, verbose=args.verbose)
        except RuntimeError:
            proposals = []

        active = sum(1 for p in proposals if (p.get("state") or "").lower() == "active")
        closed = sum(1 for p in proposals if (p.get("state") or "").lower() == "closed")
        total_votes = sum(p.get("votes") or 0 for p in proposals)
        scores = [p.get("scores_total") or 0 for p in proposals]
        avg_score = (sum(scores) / len(scores)) if scores else 0

        summary_table.add_row(
            _friendly_space(sid),
            str(active),
            str(closed),
            f"{total_votes:,}",
            f"{avg_score:,.2f}",
        )

    console.print()
    console.print(summary_table)

    if args.json:
        data = []
        for space in spaces_info:
            data.append({
                "dao": _friendly_space(space.get("id", "")),
                "space_id": space.get("id"),
                "members": space.get("followersCount"),
                "proposals_count": space.get("proposalsCount"),
            })
        export_json(data, args.json)
    if args.csv:
        data = []
        for space in spaces_info:
            data.append({
                "dao": _friendly_space(space.get("id", "")),
                "space_id": space.get("id"),
                "members": space.get("followersCount"),
                "proposals_count": space.get("proposalsCount"),
            })
        export_csv(data, args.csv)


# ---------------------------------------------------------------------------
# Argument parser
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    """Build the argparse CLI parser with subcommands.

    Returns:
        Configured ArgumentParser.
    """
    parser = argparse.ArgumentParser(
        prog="governance-tracker",
        description="Track DAO governance proposals across major protocols.",
    )
    parser.add_argument("--no-cache", action="store_true", help="Skip cache, fetch fresh data")
    parser.add_argument("--verbose", action="store_true", help="Show debug information")

    sub = parser.add_subparsers(dest="command", help="Available commands")

    # --- proposals ---
    p_proposals = sub.add_parser("proposals", help="List proposals from tracked DAOs")
    p_proposals.add_argument("--daos", type=str, default=None, help="Comma-separated DAO names (default: all)")
    p_proposals.add_argument("--state", choices=["active", "closed", "pending", "all"], default="active", help="Filter by state")
    p_proposals.add_argument("--limit", type=int, default=20, help="Max proposals (default: 20)")
    p_proposals.add_argument("--sort", choices=["date", "votes", "score"], default="date", help="Sort by")
    p_proposals.add_argument("--json", type=str, default=None, metavar="FILE", help="Export to JSON file")
    p_proposals.add_argument("--csv", type=str, default=None, metavar="FILE", help="Export to CSV file")
    p_proposals.set_defaults(func=cmd_proposals)

    # --- search ---
    p_search = sub.add_parser("search", help="Search proposals by keyword")
    p_search.add_argument("keyword", type=str, help="Search keyword")
    p_search.add_argument("--daos", type=str, default=None, help="Comma-separated DAO names")
    p_search.add_argument("--limit", type=int, default=50, help="Max proposals to search through")
    p_search.add_argument("--json", type=str, default=None, metavar="FILE")
    p_search.add_argument("--csv", type=str, default=None, metavar="FILE")
    p_search.set_defaults(func=cmd_search)

    # --- dao ---
    p_dao = sub.add_parser("dao", help="Show stats for a specific DAO")
    p_dao.add_argument("dao_name", type=str, help="DAO name (e.g. uniswap, aave, maker)")
    p_dao.add_argument("--limit", type=int, default=100, help="Max proposals to analyze")
    p_dao.add_argument("--json", type=str, default=None, metavar="FILE")
    p_dao.set_defaults(func=cmd_dao)

    # --- voters ---
    p_voters = sub.add_parser("voters", help="Show top voters for a proposal")
    p_voters.add_argument("proposal_id", type=str, help="Snapshot proposal ID")
    p_voters.add_argument("--limit", type=int, default=50, help="Max voters to show")
    p_voters.add_argument("--json", type=str, default=None, metavar="FILE")
    p_voters.add_argument("--csv", type=str, default=None, metavar="FILE")
    p_voters.set_defaults(func=cmd_voters)

    # --- compare ---
    p_compare = sub.add_parser("compare", help="Compare governance activity across DAOs")
    p_compare.add_argument("--daos", type=str, default=None, help="Comma-separated DAO names")
    p_compare.add_argument("--json", type=str, default=None, metavar="FILE")
    p_compare.add_argument("--csv", type=str, default=None, metavar="FILE")
    p_compare.set_defaults(func=cmd_compare)

    return parser


# ---------------------------------------------------------------------------
# Main entry
# ---------------------------------------------------------------------------


def main() -> None:
    """CLI entry point."""
    parser = build_parser()
    args = parser.parse_args()

    if not args.command:
        parser.print_help()
        console.print("\n[bold]Quick start:[/bold] python tracker.py proposals --state active")
        return

    try:
        args.func(args)
    except KeyboardInterrupt:
        console.print("\n[dim]Interrupted.[/dim]")
        sys.exit(1)
    except Exception as exc:
        if args.verbose:
            console.print_exception()
        else:
            console.print(f"[red]Error: {exc}[/red]")
        sys.exit(1)


if __name__ == "__main__":
    main()
