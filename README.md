# ZenMux Register Kit

API-first automation toolkit for **ZenMux** account bootstrap, challenge handling, and API-key creation.

This repository is a cleaned, public-ready snapshot of a working research pipeline.  
It focuses on:

- HTTP session bootstrap and email OTP login
- Cloudflare Turnstile token minting (persistent local broker)
- reCAPTCHA audio challenge solving when `needVerify` is required
- API key creation and optional free-model probe
- batch / farming / session inventory helpers

> **Important**
>
> - Do **not** commit secrets, cookies, API keys, or proxy credentials.
> - Provide all private configuration through environment variables (see `.env.example`).
> - Temporary-email domains may be rejected or de-whitelisted by the platform over time.
> - Creating keys does **not** guarantee free-model access; platform policy / whitelist / credits still apply.

## Architecture

```text
batch_api.py
  ├─ HTTP: bootstrap → send/verify email code → user info → create API key
  ├─ Turnstile: prefer persistent local broker (turnstile_pool_service.py)
  └─ Playwright Firefox: only when reCAPTCHA verification is required

turnstile_pool_service.py
  └─ loopback-only token broker (default 127.0.0.1:17861)

farm_keys.py / farm_from_wl.py
  └─ reuse already-verified sessions to mint additional keys

session_inventory.py
  └─ scan saved sessions and stop early after enough live ones

report_runs.py
  └─ offline/redacted summary of historical runs
```

Supporting modules:

| File | Role |
|---|---|
| `mint_worker.py` | Spawn-safe Camoufox Turnstile worker |
| `home_socks_bridge.py` | Optional local SOCKS bridge for browser clients that reject proxy auth |
| `deploy/zenmux-turnstile-pool.service` | systemd unit for the persistent token broker |
| `archive/` | Historical experimental scripts (not the main entrypoint) |

## Requirements

- Python 3.11+ recommended
- Playwright Firefox
- Camoufox browser assets
- Xvfb (for headless browser workers)
- Vosk small model for reCAPTCHA audio (path configurable)

Install Python deps:

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
playwright install firefox
```

Place a Vosk model at `./models/vosk-model-small` (or set the path used by your environment).

## Configuration

```bash
cp .env.example .env
# edit .env with your own mail provider + proxy settings
set -a; source .env; set +a
```

Minimum values you must provide yourself:

- temp-mail API base + key (`MOEMAIL_BASE`, `MOEMAIL_KEY`)
- HTTP transport proxy (`HTTP_PROXY` or `IPP_PROXY_*`)
- optional residential proxy for harder challenges (`HOME_PROXY`)

No real credentials are shipped in this repository.

## Quick start

### 1) Start the Turnstile broker (recommended)

```bash
python3 turnstile_pool_service.py --host 127.0.0.1 --port 17861
# health:
curl -sS http://127.0.0.1:17861/health
```

Or install the systemd unit from `deploy/` after adjusting paths.

### 2) Small registration batch

```bash
python3 batch_api.py --count 3 --workers 1 --skip-chat
```

Outputs (local only, gitignored):

- `out/keys_api_v2.txt`
- `out/accounts_api_v2.jsonl`
- `out/last_summary_api_v2.json`
- `out/run_<tag>.log`

### 3) Optional free-model probe

```bash
python3 batch_api.py --count 1 --workers 1 --chat
```

If the platform returns `403 access_denied` / email not whitelisted, the key may be created while the account still lacks usable free-tier permission.

### 4) Farm keys from verified sessions

```bash
python3 farm_keys.py --sessions 1 --keys-per-session 5
# or resume cookie files / inventory scan
python3 farm_from_wl.py --keys-per-session 5 --max-sessions 1
python3 session_inventory.py --limit 30 --max-sessions 2
```

### 5) Offline report

```bash
python3 report_runs.py --compact
```

## Observed speed & success rate

Field notes from sustained `batch_api.py --count 10 --workers 2 --skip-chat` runs
(API-first path + remote Turnstile broker + reCAPTCHA only when `needVerify`).
Numbers are operational ranges, not guarantees — transport health, challenge reputation,
and platform rate limits move them a lot.

### Registration speed (time-to-key)

| Metric | Typical range |
|---|---|
| Successful account wall time | mostly **40–90s** (median about **55–70s**) |
| Batch of 10 (wall clock) | **~5–7 min** when healthy; **8–12+ min** under RC / token pressure |
| Sustained throughput (healthy stretch) | about **1.3–1.8 accounts/min** (~**80–100/hour**) |
| Effective throughput with cooldowns | often **~50–80/hour** after preferred-exit cooldowns and broker restarts |

Notes:

- Two workers overlap account work, so batch wall time is much less than `10 × single-account wall`.
- Between batches, waiting for preferred reCAPTCHA exits to unblock and/or restarting the Turnstile broker (cold start ~25–30s) lowers net throughput.
- When the platform returns send-code `423 Too many requests`, a whole batch can stall near zero useful progress until cooldown.

### Success rate

#### A) Key-creation success (pipeline can finish register + `/api/api_key/create`)

| Condition | Ballpark |
|---|---|
| Healthy preferred RC exits + ready Turnstile pool | **9–10 / 10** (**90–100%**) |
| Mixed / normal long runs | about **70–90%** |
| Heavy RC blocks, rotate-only fallback, or token starvation | **50–70%**, extremes **0–20%** |

Dominant failure modes while creating keys:

1. `recaptcha/whitelist not cleared` (largest share)
2. `no remote turnstile token` (broker empty / slow / restarting)
3. `send failed: 423` (email send rate-limited)

#### B) Free-model usability (created key can call free chat models)

Creating a key is **not** the same as being allowed to use free models.

In post-run probes across first/middle/last keys and multiple free model IDs:

- `GET /api/v1/models` may still return **200** (key is recognized)
- `POST /api/v1/chat/completions` often returns **403** `access_denied`
- some live sessions also see business endpoints reject with email **not whitelisted**

So for disposable-mail cohorts under current platform policy, **free-model usable rate can be ~0% even when key-creation rate is high**.

### Practical takeaway

- Optimize the pipeline for **stable key creation** (token freshness, RC exit health, send-code backoff).
- Always verify **chat usability** on a sample (`--chat` or external probe) before assuming free-tier value.
- If free calls are 403 / not-whitelisted, registering more accounts on the same mail domain usually does not help.

## Design notes

- **Token freshness first**: Turnstile tokens are short-lived; the pool keeps one ready token and refreshes atomically.
- **Browser isolation**: reCAPTCHA failures must not kill the long-lived Turnstile worker.
- **Proxy routing split**:
  - login/API transport can use a rotating HTTP proxy
  - reCAPTCHA can prefer healthier country exits / optional sticky exits
  - blocked exits are persisted to a local cooldown file under `out/`
- **Output locking**: multi-process writers share a file lock to avoid interleaved key/account files.

## Tests

```bash
PYTHONPATH=. python3 -m unittest discover -s tests -v
python3 -m py_compile *.py tests/*.py
```

## Safety / privacy

This public snapshot intentionally removes:

- API keys and account dumps
- cookies / session files
- proxy usernames, passwords, and private host paths
- operator machine absolute paths
- runtime logs and screenshots

If you fork this project, keep `out/` and `.env` private.

## License

Use at your own risk for research and personal automation against systems you are authorized to test.
