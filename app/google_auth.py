"""One-time Google Calendar sign-in. Run from the backend folder:  python -m app.google_auth"""
from google_auth_oauthlib.flow import InstalledAppFlow

from .gcal import BASE, SCOPES, TOKEN

CREDS = BASE / "google_credentials.json"

if __name__ == "__main__":
    if not CREDS.exists():
        raise SystemExit(f"Missing {CREDS}. Download an OAuth 'Desktop app' client JSON from Google Cloud Console.")
    creds = InstalledAppFlow.from_client_secrets_file(str(CREDS), SCOPES).run_local_server(port=0)
    TOKEN.write_text(creds.to_json())
    print(f"Saved {TOKEN}. Google Calendar is connected.")
