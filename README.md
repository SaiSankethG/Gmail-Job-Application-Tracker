# Gmail Job Application Tracker

 Python automation for reading Gmail job application emails and updating an Excel tracker in place.

## Architecture Overview

The script uses the Gmail API with OAuth 2.0 read-only access. It searches recent email for application-confirmation and rejection keywords, downloads each matching message, parses the subject/body/links for company name, role, job ID, and job URL, then updates the `Applications` sheet in your Excel tracker.

Processed Gmail message IDs are stored locally in `processed_messages.json`, so the same email is not applied repeatedly. Matching prefers `Company Name + Job ID`, then `Job ID`, then exact normalized company name when no job ID is available.

## Setup

1. Create a virtual environment:

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

2. Enable the Gmail API in Google Cloud Console.

3. Configure OAuth consent and create an OAuth client:

- Application type: `Desktop app`
- Download the OAuth client JSON
- Save it in this project folder as `credentials.json`

The downloaded file may also keep Google's default name, such as `client_secret_...json`.
The script will auto-detect it if there is only one `client_secret*.json` file in this
folder.

Important: do not choose `Web application` for this local script unless you have also
configured a localhost redirect URI. The easiest and recommended option is `Desktop app`;
that JSON usually contains an `installed` section.

If you keep the file elsewhere, either update `credentials_path` in `config.json` or run with:

```bash
export GMAIL_CREDENTIALS_PATH="/absolute/path/to/downloaded-client-secret.json"
```

Google's Gmail Python quickstart currently recommends Python 3.10.7 or newer and the official Google client libraries.

4. Create your local config:

```bash
cp config.example.json config.json
```

Edit `config.json` if you want different keywords, lookback window, sender filters, or a different Excel path. By default, new users can keep `excel_path` as `Job_Application_Tracker_v2.xlsx`, which creates/uses the tracker in this project folder.

If the Excel tracker does not exist when the app starts, the script creates it automatically. In an interactive terminal it asks for comma-separated column names; press Enter to use the sample fields: `Company Name`, `Position / Role`, `Job ID`, `Job Link`, `Location`, `Work Type`, `Salary / CTC Range`, `Date Applied`, `Application Status`, `Recruiter Name`, `Recruiter Contact`, `Referral`, `Source`, `Next Follow-up Date`, `Interview Rounds`, and `Notes / Remarks`. Scheduled/non-interactive runs use these sample fields automatically.

## Run Manually

```bash
source .venv/bin/activate
python -m job_tracker --config config.json
```

The first run opens a browser for Gmail consent and writes `token.json`. Later runs reuse the token.

If you see `Missing Gmail OAuth credentials file`, the Gmail client-secret JSON has not been downloaded or the configured path is wrong. This is different from `token.json`, which the script creates automatically only after the first OAuth login.

If the browser shows `Error 403: access_denied`, the API client is being reached, but Google is refusing that account. In Google Cloud Console, open the same project, go to `APIs & Services > OAuth consent screen` or `Google Auth Platform > Audience`, and add the exact Gmail account as a test user while the app is in Testing. Also confirm Gmail API is enabled in that same project. There is usually no waiting period after enabling the Gmail API.

If Google shows `Error 403: access_denied`, the script reached Google successfully, but
the OAuth consent screen blocked the account. In Google Cloud Console, open
`APIs & Services` / `OAuth consent screen` or `Google Auth Platform`, then add the exact
Gmail account you are signing in with under `Audience` / `Test users`. Also confirm the
Gmail API is enabled in the same Google Cloud project as the OAuth client.

## Enrich Existing Excel Rows

To fetch details from existing `Job Link` values and fill blank supported columns such as `Location`, `Work Type`, and `Salary / CTC Range`, run:

```bash
python -m job_tracker --config config.json --enrich-existing
```

To test only a few rows:

```bash
python -m job_tracker --config config.json --enrich-existing --max-enrich-rows 5
```

The script only writes to columns that are present in the workbook and fills blank or placeholder values. It does not overwrite manually entered values. Some job portals require login or JavaScript, so those links may not expose location/salary through a simple fetch.

## Daily Schedule

### macOS/Linux cron

Run daily at `00:00`:

```cron
0 0 * * * cd /Users/saisankethg/Documents/Job\ Application\ Tracker && /Users/saisankethg/Documents/Job\ Application\ Tracker/.venv/bin/python -m job_tracker --config config.json
```

### Windows Task Scheduler

Create a daily trigger at midnight and set:

- Program: `python`
- Arguments: `-m job_tracker --config config.json`
- Start in: the project folder

## Security Notes

- Do not commit `credentials.json`, `token.json`, `config.json`, or `processed_messages.json`.
- The OAuth scope is Gmail read-only: `https://www.googleapis.com/auth/gmail.readonly`.
- Keep the Excel file path and credentials path in config, not in code.
- If Gmail scopes change, delete `token.json` and authorize again.

## Sources

- [Gmail API Python quickstart](https://developers.google.com/gmail/api/quickstart/python)
- [Gmail API list messages guide](https://developers.google.com/workspace/gmail/api/guides/list-messages)
