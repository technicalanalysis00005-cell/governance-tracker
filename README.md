# governance-tracker

CLI tool for tracking DAO governance proposals across major DeFi protocols.

## Tracked DAOs

| DAO | Snapshot Space |
|-----|---------------|
| Uniswap | `uniswap` |
| Aave | `aave.eth` |
| ENS | `ens.eth` |
| Gitcoin | `gitcoindao.eth` |
| Compound | `comp-vote.eth` |
| Maker | `makerdao.eth` |
| Lido | `lido-snapshot.eth` |
| Optimism | `opcollective.eth` |
| Arbitrum | `arbitrumfoundation.eth` |
| Curve | `curve.eth` |

## Install

```bash
cd governance-tracker
pip install -r requirements.txt
```

## Usage

### List proposals

```bash
# Active proposals across all DAOs
python tracker.py proposals --state active

# Recent proposals (default: last 20)
python tracker.py proposals --limit 30

# Proposals from specific DAOs
python tracker.py proposals --daos uniswap,aave --state all

# Sort by votes
python tracker.py proposals --sort votes

# Export to JSON
python tracker.py proposals --state active --json active.json

# Export to CSV
python tracker.py proposals --csv proposals.csv
```

### Search proposals

```bash
python tracker.py search "treasury"
python tracker.py search "fee switch" --daos uniswap,curve
python tracker.py search "upgrade" --limit 50 --json results.json
```

### DAO statistics

```bash
python tracker.py dao uniswap
python tracker.py dao aave --json
python tracker.py dao maker --limit 50
```

### Top voters

```bash
python tracker.py voters <proposal-id>
python tracker.py voters <proposal-id> --limit 20
python tracker.py voters <proposal-id> --json voters.json
```

### Compare DAOs

```bash
python tracker.py compare
python tracker.py compare --daos uniswap,aave,maker,lido
python tracker.py compare --csv comparison.csv
```

## Global Flags

| Flag | Description |
|------|-------------|
| `--json FILE` | Export output to JSON file |
| `--csv FILE` | Export output to CSV file |
| `--no-cache` | Skip cache, fetch fresh data |
| `--verbose` | Show debug information |

## Caching

Results cached to `~/.governance-tracker-cache/` for 5 minutes. Use `--no-cache` to bypass.

## APIs Used

- **Snapshot** (public, no key): `https://hub.snapshot.org/graphql`
- **Tally** (public): `https://api.tally.org/query`

Rate limited to 2 req/s with automatic retry on failure.

## License

MIT
