# ChipForge Miner CLI - Command Reference

## Overview
The `miner_cli.py` tool provides a command-line interface for miners to interact with the ChipForge challenge system.

## Common Arguments
These arguments can be used with any command, before or after the command name:

- `--wallet.name <name>` - Wallet name (default: `MINER_WALLET_NAME` from `.env`, else `"default"`)
- `--wallet.hotkey <hotkey>` - Wallet hotkey (default: `MINER_HOTKEY`, else `"default"`)
- `--wallet.path <dir>` - Wallet directory (default: `MINER_WALLET_DIR` from `.env`, else `~/.bittensor/wallets`)
- `--api_url <url>` - Challenge server API URL (default: `CHALLENGE_API_URL`, else `https://api.chipforge.io`)

**Note:** values in `.env` (see `.env.example`) are used as defaults.

`status`, `submissions` and `submit --check_status` read your submission history, which the
server only returns to the hotkey's owner: the CLI signs that request with your hotkey.

**Docker:** `make cli ARGS="status"`, `make submit FILE=solution.zip`.

---

## Commands

### 1. `status` - Show Current Challenge Status

Displays the active challenge information and your submissions.

**Usage:**
```bash
python3 python_scripts/miner_cli.py status [--wallet.name NAME] [--wallet.hotkey HOTKEY] [--api_url URL]
```

**Example:**
```bash
# Using .env file
python3 python_scripts/miner_cli.py status

# With explicit arguments
python3 python_scripts/miner_cli.py status \
    --wallet.name my_wallet \
    --wallet.hotkey my_hotkey \
    --api_url https://api.chipforge.io
```

**Output:**
- Active challenge ID
- Time remaining (if challenge is active)
- Challenge description
- Winner baseline score
- Your submissions (top 10 most recent)
  - Submission ID
  - Status (pending, processing, evaluated, failed, rejected)
  - Score (if available)
  - Submission timestamp

---

### 2. `submissions` - List All Submissions

Lists all your submissions for a challenge.

**Usage:**
```bash
python3 python_scripts/miner_cli.py submissions [--challenge_id CHALLENGE_ID] [--wallet.name NAME] [--wallet.hotkey HOTKEY] [--api_url URL]
```

**Options:**
- `--challenge_id <id>` - Specific challenge ID (default: uses active challenge)

**Example:**
```bash
# List submissions for active challenge
python3 python_scripts/miner_cli.py submissions

# List submissions for specific challenge
python3 python_scripts/miner_cli.py submissions --challenge_id challenge_123
```

**Output:**
- Total number of submissions
- For each submission:
  - Submission ID
  - Status
  - Score (if available)
  - File hash
  - Submission timestamp

---

### 3. `download` - Download the Challenge

Downloads the challenge package (specification, testbench, templates) and extracts it,
plus the challenge information as JSON. Hidden test cases stay with the validators.

**Usage:**
```bash
python3 python_scripts/miner_cli.py download [--output DIR] [--challenge_id CHALLENGE_ID] [--wallet.name NAME] [--wallet.hotkey HOTKEY] [--api_url URL]
```

**Options:**
- `--output <dir>` or `-o <dir>` - Output directory (default: `./challenges/<challenge_id>`)
- `--challenge_id <id>` - Specific challenge ID (default: uses active challenge)

**Example:**
```bash
# Download active challenge to default location
python3 python_scripts/miner_cli.py download

# Download to specific directory
python3 python_scripts/miner_cli.py download --output ./my_challenges

# Download specific challenge
python3 python_scripts/miner_cli.py download --challenge_id challenge_123 --output ./challenge_123
```

**Output:**
- Challenge information JSON file: `challenge_<id>_info.json`
- Challenge package `<id>.zip`, extracted into the output directory

---

### 3b. `logs` - Full Evaluation Logs of Your Submission

The website shows a summary of each validator's evaluation (gates, metrics, error code and
message). The complete EDA logs are only given to the miner who made the submission, and only
after its batch has closed. The request is signed with your hotkey.

```bash
python3 python_scripts/miner_cli.py logs <submission_id> [--output DIR]
```

Saves one JSON file per validator to `./evaluation_logs/<submission_id>/` and prints each
validator's score and notes.

---

### 3c. `reveals` and `reveal-download` - Winning Designs

When the subnet reveals winning designs (see the reveal policy on the leaderboard's Winners
tab), any hotkey registered on the subnet can download them. Downloads are signed with your
hotkey, limited per day and logged.

```bash
# Reveal policy and the status of each winning design of the active challenge
python3 python_scripts/miner_cli.py reveals [--challenge_id ID]

# Download a revealed design to ./revealed_designs/<submission_id>.zip
python3 python_scripts/miner_cli.py reveal-download <submission_id> [--output DIR]
```

The download is checked against the design's sha256 before it is saved. Submitting a
byte-identical copy of a winning design is refused by the challenge server.

---

### 4. `submit` - Submit Solution

Submits a solution ZIP file to the challenge server.

**Usage:**
```bash
python3 python_scripts/miner_cli.py submit <file> [--challenge_id CHALLENGE_ID] [--check_status] [--dry_run] [--wallet.name NAME] [--wallet.hotkey HOTKEY] [--api_url URL]
```

**Arguments:**
- `<file>` - **Required** - Path to solution ZIP file

**Options:**
- `--challenge_id <id>` - Specific challenge ID (default: uses active challenge)
- `--check_status` - Show previous submissions before submitting
- `--dry_run` - Validate ZIP file but don't submit (safe testing)

**Example:**
```bash
# Submit solution (using .env for credentials)
python3 python_scripts/miner_cli.py submit solution.zip

# Submit with check status
python3 python_scripts/miner_cli.py submit solution.zip --check_status

# Dry run (validate only, don't submit)
python3 python_scripts/miner_cli.py submit solution.zip --dry_run

# Submit to specific challenge
python3 python_scripts/miner_cli.py submit solution.zip --challenge_id challenge_123

# Full example with all options
python3 python_scripts/miner_cli.py submit solution.zip \
    --challenge_id challenge_123 \
    --check_status \
    --wallet.name my_wallet \
    --wallet.hotkey my_hotkey \
    --api_url https://api.chipforge.io
```

**Validation:**
- File must exist
- File must be a ZIP file
- File size must be ≤ 50 MB (the server's limit)
- ZIP file must be valid

**Output:**
- File information (name, size)
- Challenge ID
- Previous submissions (if `--check_status` used)
- Submission ID
- Submission status

#### Submission fee

The subnet can charge a small fee in TAO for each submission (`miner_cli.py fee` shows whether it does, the amount
and the fee wallet). When it does, `submit` handles it:

1. The server first checks that it would take your submission (window, cooldown, one design at a time). Nothing is
   paid if it would not.
2. The CLI shows the amount and the fee wallet and asks before sending (`--yes` skips the question). The transfer is
   made from your **coldkey** and the CLI waits until its block is finalized (about half a minute).
3. The design is uploaded with the payment reference (`<block number>-<extrinsic index>`, e.g. `8657950-6`).

```bash
python3 python_scripts/miner_cli.py fee                                   # the fee, your credits, your payments
python3 python_scripts/miner_cli.py submit solution.zip                   # pay from your coldkey, then submit
python3 python_scripts/miner_cli.py submit solution.zip --yes             # the same, without the question
python3 python_scripts/miner_cli.py submit solution.zip --payment 8657950-6   # you already paid (see below)
```

Good to know:

- **Coldkey not on this machine?** Send the fee yourself (for example `btcli wallet transfer`) from the coldkey that
  owns your hotkey, or from the hotkey itself, to the fee wallet, then submit with `--payment <block>-<extrinsic
  index>` (shown by btcli and by block explorers; `8657950-0006` works too).
- **You never pay twice for one submission.** A payment is used up only when a submission is accepted. If the upload
  fails, the payment is remembered in `~/.chipforge/fee_payments.json` and your next `submit` uses it.
- **Exact amount or more.** Less than the fee is refused and cannot be topped up; more is accepted and kept.
- **The payment must be recent** (see `fee`: "Use within") and comes from your hotkey or its coldkey. Each transfer
  pays for one submission.
- **`replace` is free**; **`withdraw` gives the fee back as a credit** that pays for your next submission.
- **Credits**: if a submission is lost through a fault on the subnet's side, the team gives you a credit. A credit is
  used before anything is paid.
- **No refunds in TAO.** Paid and it was not accepted? Send the payment reference and your hotkey to the team; every
  payment can be checked on chain.
- The CLI never sends more than 1 TAO for one submission, whatever the server asks (`MAX_SUBMISSION_FEE_TAO`).
- `--chain_endpoint ws://...` (or `SUBTENSOR_CHAIN_ENDPOINT`) pays through your own node.

---

### 5. `replace` - Replace Your Queued Submission

Replace a submission that is still **queued** (no validator has picked it up yet) with a new design. The new design
keeps the old one's **place in the queue** and does not use another submission slot. It draws new hidden tests, like
any new submission. Each design can be replaced a limited number of times (3 by default), and replacing usually still
works while submissions are paused.

```bash
python python_scripts/miner_cli.py replace path/to/new_design.zip                       # your only queued submission
python python_scripts/miner_cli.py replace path/to/new_design.zip --submission-id <id>  # a specific one
```

Once a validator has started evaluating a submission it can no longer be replaced (the server answers 409).
The replaced submission disappears from the leaderboard; only the new one is shown.

---

### 6. `withdraw` - Withdraw Your Queued Submission

Not confident in a design you submitted? Withdraw it while it is still **queued** (no validator has picked it up yet).
It leaves the competition for good, disappears from the leaderboard, and your **submission attempt is refunded**, so
you can submit again right away (no cooldown follows a withdrawn design). You can withdraw up to 3 submissions per
challenge (the server's limit; `withdrawals_per_hotkey` in the public rules).

```bash
python python_scripts/miner_cli.py withdraw                          # your only queued submission (asks to confirm)
python python_scripts/miner_cli.py withdraw --submission-id <id>     # a specific one
python python_scripts/miner_cli.py withdraw --submission-id <id> --yes   # no confirmation prompt
```

Once a validator has started evaluating a submission it can no longer be withdrawn (the server answers 409).

## Using with .env File

Create a `.env` file in the project root:

```bash
MINER_WALLET_DIR=~/.bittensor/wallets
MINER_WALLET_NAME=your_wallet_name
MINER_HOTKEY=your_hotkey_name
CHALLENGE_API_URL=https://api.chipforge.io
FILE_TO_SUBMIT=path/to/solution.zip
```

Then you can use commands without specifying wallet/API arguments:

```bash
python3 python_scripts/miner_cli.py status
python3 python_scripts/miner_cli.py submit solution.zip
```

---

## Using submit_solution.sh Script

The shell script `submit_solution.sh` provides a convenient wrapper:

```bash
./submit_solution.sh
```

This script:
1. Checks if `.env` file exists
2. Validates all required environment variables
3. Checks if solution file exists
4. Runs the submit command with `--check_status`

**Required .env variables:**
- `MINER_WALLET_NAME` (and `MINER_WALLET_DIR` if not `~/.bittensor/wallets`)
- `MINER_HOTKEY`
- `CHALLENGE_API_URL`
- `FILE_TO_SUBMIT`

---

## Error Handling

The CLI provides clear error messages:
- ❌ File not found
- ❌ File size exceeds the 50 MB limit
- ❌ No active challenge found
- ❌ ZIP validation failed
- ❌ Missing environment variables (in shell script)

---

## Quick Reference

| Command | Description | Required Args |
|---------|-------------|---------------|
| `status` | Show challenge status | None |
| `submissions` | List submissions | None |
| `download` | Download challenge | None |
| `submit` | Submit solution | `<file>` |

---

## Examples Summary

```bash
# Check status
python3 python_scripts/miner_cli.py status

# List all submissions
python3 python_scripts/miner_cli.py submissions

# Download challenge
python3 python_scripts/miner_cli.py download

# Test submission (dry run)
python3 python_scripts/miner_cli.py submit solution.zip --dry_run

# Submit solution
python3 python_scripts/miner_cli.py submit solution.zip --check_status

# Use shell script
./submit_solution.sh
```

