# Handle Hunter

A Windows-first Python CLI that generates memorable Telegram handles, ranks
them to a specific taste, checks them one at a time, and claims the first
verified free one for **one personal account**.

Start it once and leave it running. It keeps going until it verifies a claim or
you press `Ctrl+C`. Progress is durable, so a restart safely continues.

- Local generation and ranking. `--preview` needs no Telegram login.
- Single Telethon user session, stored in a private local directory.
- SQLite progress bound to the confirmed account ID.
- Full flood-wait handling, temporary-network backoff, and crash-safe claims.
- Stops after the first verified success; a normal restart will not replace it.

## Why "preferred 3-6" means claims start at 5

The generator is designed around 3-6 character handles, but ordinary (free)
Telegram claims need at least **5** characters. Four-character and shorter
usernames are sold through Telegram's Fragment marketplace, so a normal
`account.updateUsername` cannot take them. Five characters is Telegram's
current ordinary minimum; six is the next length up.

For that reason the claim pool contains only **5- and 6-character** handles that
start with an ASCII letter. Letters and optional digits follow. Five is favoured
in ranking, while unusually strong six-character shapes are deliberately mixed
forward. Names Telegram reports as purchase-only are skipped permanently, even
when they are 5+ characters.

## Taste and ranking

The ranker favours:

- 5-character names over 6-character ones, all else equal
- palindromes such as `rever`
- repeated syllables such as `mimimi`
- letter-digit alternation such as `v7v7v`
- intentional digit rhythms (`777`, `123`, mirrored digits)
- pronounceable consonant-vowel shapes such as `bapor`, `vanti`
- compact, clean letter patterns

Pure random strings sink to the bottom. The pool is deterministic for a seed,
and a few hand-picked examples seed it so the preview is legible. Families plus
lengths are round-robined inside each quality tier. A strong six-character
palindrome/repeat/alternation is therefore tested before the long tail of
ordinary five-character names, and no single shape floods the run.

The examples above are taste illustrations only. Their availability is
unknown.

## Requirements

- Windows 10/11
- Python 3.10 or newer (tested with 3.15)
- Telegram API credentials from <https://my.telegram.org>
- `telethon==1.46.0` (pinned in `requirements.txt`)

Use a **personal** Telegram account that already has a basic username you are
willing to replace. A successful claim changes that username.

## Install (PowerShell)

```powershell
cd $HOME
git clone https://github.com/porsci/handle-hunter.git
cd .\handle-hunter

py -3 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
```

If PowerShell blocks activation:

```powershell
Set-ExecutionPolicy -Scope Process Bypass
.\.venv\Scripts\Activate.ps1
```

## API credentials

Create an application at <https://my.telegram.org> -> API development tools.
Then set both variables in the current PowerShell window:

```powershell
$env:TG_API_ID = "1234567"
$env:TG_API_HASH = "0123456789abcdef0123456789abcdef"
```

To keep them for future terminals, use `setx` and then open a new terminal:

```powershell
setx TG_API_ID "1234567"
setx TG_API_HASH "0123456789abcdef0123456789abcdef"
```

The script reads credentials only from the environment. It never writes the
API hash into the database or logs; the file logger redacts both values.

## Preview (no login, no checks)

```powershell
python .\handle_hunter.py --preview
```

Print more or use another deterministic seed:

```powershell
python .\handle_hunter.py --preview --count 60
python .\handle_hunter.py --preview --seed birthday-2026
```

Sample output (`--preview`, first 18 of 30 shown):

```text
Handle Hunter preview - next 30 local candidates
seed: handle-hunter-v1   pool: 48,144   nothing is checked or claimed

  #  handle score  why it ranked highly
------------------------------------------------------------------------------
  1  v7v7v    255  palindrome (same both ways); letter-digit alternation; repeats 'v7' 2.5x
  2  u2u2u    183  palindrome (same both ways); letter-digit alternation; repeats 'u2' 2.5x
  3  lollol   139  palindrome (same both ways); repeats 'lol' 2x; easy consonant-vowel flow
  4  rotor    181  palindrome (same both ways); easy consonant-vowel flow; compact 5-character shape
  5  civic    181  palindrome (same both ways); easy consonant-vowel flow; compact 5-character shape
  6  ur22ru   107  palindrome (same both ways); easy consonant-vowel flow; digit rhythm '22'
  7  r7i7g     73  letter-digit alternation; digit rhythm '77'; compact 5-character shape
  8  s2e2g     73  letter-digit alternation; digit rhythm '22'; compact 5-character shape
  9  a1b2c3   144  letter-digit alternation; digit run 123
 10  mimimi   167  repeats 'mi' 3x; easy consonant-vowel flow
 11  bapor    123  easy consonant-vowel flow; compact 5-character shape
 12  vanti    123  easy consonant-vowel flow; compact 5-character shape
 13  lumo42   117  easy consonant-vowel flow; digit pair
 14  i3i3i    183  palindrome (same both ways); letter-digit alternation; repeats 'i3' 2.5x
 15  i6i6i    183  palindrome (same both ways); letter-digit alternation; repeats 'i6' 2.5x
 16  nonnon   139  palindrome (same both ways); repeats 'non' 2x; easy consonant-vowel flow
 17  kayak    181  palindrome (same both ways); easy consonant-vowel flow; compact 5-character shape
 18  level    181  palindrome (same both ways); easy consonant-vowel flow; compact 5-character shape
...
------------------------------------------------------------------------------
Availability is unknown until claim mode asks Telegram.
```

## First login

```powershell
python .\handle_hunter.py login
```

Telethon prompts locally for the phone number, the login code, and the
two-step verification password only if one is enabled. The script then prints
the selected account ID and current basic username.

The first time an account is seen, confirm with `yes` that this is the intended
account and that a successful claim may replace its current basic username.
That confirmation and the baseline username are stored against the account ID.
`login` does not check or claim anything.

## Claim (run until success or stop)

```powershell
python .\handle_hunter.py claim
```

If the account was not confirmed by `login`, claim mode asks once before
starting. It then:

1. Recovers any saved pending claim or external username change.
2. Checks candidates sequentially with `account.checkUsername`.
3. Treats invalid, occupied, purchase-only, flood-wait, and transient failures
   separately.
4. Commits the candidate to `pending` **before** calling
   `account.updateUsername`.
5. Verifies the resulting username and stops only after a confirmed success.

Optional tuning:

```powershell
python .\handle_hunter.py claim --cooldown-hours 12
python .\handle_hunter.py claim --delay 2.0
```

`--cooldown-hours` controls how long occupied names wait before being revisited
(default 6). `--delay` is the minimum gap between checks (default 1.4 seconds,
plus jitter). When the generated pool is exhausted, the tool waits until the
earliest cooldown and then revisits occupied names. Invalid and purchase-only
names stay retired.

Stop with `Ctrl+C`. A pending claim stays saved.

## Resume

Run the same command again:

```powershell
python .\handle_hunter.py claim
```

Progress resumes from SQLite. If completion was already recorded, a normal
restart prints the claimed handle and exits instead of replacing it. Otherwise
the script first asks Telegram for the account's current username:

- If it differs from the confirmed baseline, the change is treated as landed
  (or as an outside change). It is verified, recorded, and the run stops.
- If the pending name is still absent, that name is retried first.

This means a username you changed outside the tool is also protected. Use
`--force` to deliberately search again from the new name (this can replace the
current handle):

```powershell
python .\handle_hunter.py claim --force
```

## Status

```powershell
python .\handle_hunter.py status
```

Shows the bound account, baseline, completion state, and check counts without
logging in.

## Error handling

| Telegram result | Treatment |
| --- | --- |
| Name available | `updateUsername` immediately |
| Taken during the gap | Saved as occupied, cooldown, keep searching |
| `USERNAME_INVALID` | Retired permanently |
| `USERNAME_PURCHASE_AVAILABLE` | Retired permanently, called out as purchase-only |
| `FLOOD_WAIT_X` | Sleeps the full X seconds, persisted, then retries |
| Connection/RPC timeout | Exponential backoff, reconnect, re-check current username |
| Session unauthorised | Stops and asks you to run `login` again |
| Claim result ambiguous | Stops with the pending row saved; restart resolves it |

Only one instance can use a data directory at a time.

## Local files and privacy

Default location: `%LOCALAPPDATA%\HandleHunter`

```text
handle_hunter.log      rotating log, API credentials redacted
progress.sqlite3       account binding, progress, pending claim, completion
session\               private Telethon session directory
```

On Windows the directory is restricted with `icacls` to the current user, and
the session/database files are set to owner-only mode where supported. The
directory is not uploaded anywhere.

The database is bound to the numeric account ID. Logging in with a different
account creates a separate progress record instead of mixing searches.

Use `--home D:\somewhere\private` or `HANDLE_HUNTER_HOME` to relocate all local
state.

## Command reference

```text
python handle_hunter.py --preview [--count N] [--seed S]
python handle_hunter.py login
python handle_hunter.py claim [--cooldown-hours H] [--delay S] [--force]
python handle_hunter.py status
```

Global options (`--home`, `--seed`) go before the subcommand.

## Limitations

- Telegram rate limits are real. Long flood waits are honoured, so a run can
  idle for hours.
- Availability is a moving target; another account can take a name between the
  check and the claim.
- The pool is large but finite. Retired invalid/purchase-only names are not
  regenerated.
- Changing the username breaks old `t.me` links to the previous handle.
- This tool claims for one account at a time; it does not run multiple accounts
  in parallel.

## License

MIT. See `LICENSE`.
