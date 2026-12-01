"""One-time Google OAuth helper to generate google_token.json for tonka_agent."""

import argparse
import os
from google_auth_oauthlib.flow import InstalledAppFlow
from gsuite import CREDS_FILE, SCOPES, TOKEN_FILE


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--no-browser", action="store_true")
    args = parser.parse_args()

    if not os.path.exists(CREDS_FILE):
        raise SystemExit(f"Не найден файл {CREDS_FILE}. Положи туда OAuth JSON из Google Cloud Console.")

    flow = InstalledAppFlow.from_client_secrets_file(CREDS_FILE, SCOPES)
    creds = flow.run_local_server(
        host="127.0.0.1",
        port=args.port,
        open_browser=not args.no_browser,
        access_type="offline",
        prompt="consent",
    )
    with open(TOKEN_FILE, "w", encoding="utf-8") as f:
        f.write(creds.to_json())
    os.chmod(TOKEN_FILE, 0o600)
    print(f"OK! Токен сохранен в {TOKEN_FILE}")


if __name__ == "__main__":
    main()
