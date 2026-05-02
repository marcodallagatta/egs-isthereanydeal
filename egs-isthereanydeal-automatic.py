import json
import hashlib
import base64
import os
import secrets
import time
import urllib.parse
import webbrowser
from http.server import HTTPServer, BaseHTTPRequestHandler

import requests


# ---------------------------------------------------------------------------
# OAuth helpers
# ---------------------------------------------------------------------------

ITAD_AUTH_URL  = "https://isthereanydeal.com/oauth/authorize/"
ITAD_TOKEN_URL = "https://isthereanydeal.com/oauth/token/"
REDIRECT_URI   = "http://localhost:8000/callback"

SCOPES        = "coll_read coll_write"
IMPORT_TAG    = "egs-auto-import"
EGS_SHOP_NAME = "Epic Game Store"


def _pkce_pair():
    """Generate a PKCE code_verifier / code_challenge pair."""
    verifier  = secrets.token_urlsafe(64)
    digest    = hashlib.sha256(verifier.encode()).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode()
    return verifier, challenge


class _CallbackHandler(BaseHTTPRequestHandler):
    """Tiny one-shot HTTP handler that captures the OAuth callback."""

    auth_code = None

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        params = urllib.parse.parse_qs(parsed.query)
        if "code" in params:
            _CallbackHandler.auth_code = params["code"][0]
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"<h2>Authorized! You can close this tab.</h2>")
        else:
            self.send_response(400)
            self.end_headers()
            self.wfile.write(b"<h2>Authorization failed.</h2>")

    def log_message(self, *args):  # silence request logging
        pass


def get_oauth_token(client_id: str, client_secret: str) -> str:
    """
    Run the Authorization Code + PKCE flow interactively.

    Opens the user's browser, starts a local callback server, exchanges
    the code for an access token, and returns the token string.
    """
    verifier, challenge = _pkce_pair()
    state = secrets.token_urlsafe(16)

    params = {
        "response_type": "code",
        "client_id":     client_id,
        "redirect_uri":  REDIRECT_URI,
        "scope":         SCOPES,
        "state":         state,
        "code_challenge":        challenge,
        "code_challenge_method": "S256",
    }
    auth_url = ITAD_AUTH_URL + "?" + urllib.parse.urlencode(params)

    print(f"\nOpening browser for ITAD authorization...\n{auth_url}\n")
    webbrowser.open(auth_url)

    # Wait for callback
    server = HTTPServer(("localhost", 8000), _CallbackHandler)
    print("Waiting for OAuth callback on http://localhost:8000 ...")
    while _CallbackHandler.auth_code is None:
        server.handle_request()
    auth_code = _CallbackHandler.auth_code

    # Exchange code for token
    resp = requests.post(
        ITAD_TOKEN_URL,
        data={
            "grant_type":    "authorization_code",
            "code":          auth_code,
            "redirect_uri":  REDIRECT_URI,
            "client_id":     client_id,
            "client_secret": client_secret,
            "code_verifier": verifier,
        },
    )
    resp.raise_for_status()
    token_data = resp.json()
    access_token = token_data.get("access_token")
    if not access_token:
        raise RuntimeError(f"Token exchange failed: {token_data}")

    print("OAuth token obtained successfully.\n")
    return access_token


# ---------------------------------------------------------------------------
# Copies-based collection upload
# ---------------------------------------------------------------------------

def get_existing_import_ids(access_token: str) -> set:
    """
    Fetch the user's current copies and return the set of game IDs that
    already have the IMPORT_TAG, so we can skip re-adding them.
    """
    resp = requests.get(
        "https://api.isthereanydeal.com/collection/copies/v1",
        headers={"Authorization": f"Bearer {access_token}"},
    )
    resp.raise_for_status()
    copies = resp.json()

    already_imported = set()
    for copy in copies:
        tags = [t["tag"] for t in copy.get("tags", [])]
        if IMPORT_TAG in tags:
            already_imported.add(copy["game"]["id"])

    print(f"Found {len(already_imported)} game(s) already imported (tagged '{IMPORT_TAG}').")
    return already_imported


def get_egs_shop_id() -> int | None:
    """
    Fetch the ITAD shop list and return the numeric ID for the Epic Games Store.
    Returns None if the shop cannot be found.
    """
    resp = requests.get("https://api.isthereanydeal.com/service/shops/v1")
    resp.raise_for_status()
    shops = resp.json()

    for shop in shops:
        if shop.get("title") == EGS_SHOP_NAME:
            print(f"Found '{EGS_SHOP_NAME}' with shop ID: {shop['id']}")
            return shop["id"]

    print(f"Warning: Could not find '{EGS_SHOP_NAME}' in the ITAD shop list.")
    return None


def upload_copies(game_ids: list[str], already_imported: set, egs_shop_id: int | None,
                  access_token: str) -> None:
    """
    POST new copies to the user's ITAD collection, skipping any game IDs that
    are already tagged as imported or have no valid ITAD ID.
    """
    to_add = [gid for gid in game_ids if gid and gid not in already_imported]
    skipped_no_id  = sum(1 for gid in game_ids if not gid)
    skipped_exists = len(game_ids) - skipped_no_id - len(to_add)

    if skipped_no_id:
        print(f"Skipping {skipped_no_id} game(s) with no ITAD ID match.")
    if skipped_exists:
        print(f"Skipping {skipped_exists} game(s) already in collection.")

    if not to_add:
        print("No new games to add. Collection is already up to date.")
        return

    payload = [
        {
            "gameId":   gid,
            "redeemed": True,
            "shop":     egs_shop_id,
            "price":    None,
            "note":     None,
            "tags":     [IMPORT_TAG],
        }
        for gid in to_add
    ]

    # Chunk into batches of 500
    chunk_size = 500
    total_sent = 0
    for i in range(0, len(payload), chunk_size):
        chunk = payload[i : i + chunk_size]
        resp  = requests.post(
            "https://api.isthereanydeal.com/collection/copies/v1",
            headers={
                "Authorization": f"Bearer {access_token}",
                "Content-Type":  "application/json",
            },
            json=chunk,
        )
        if resp.status_code == 201:
            total_sent += len(chunk)
            print(f"  Batch {i // chunk_size + 1}: {len(chunk)} copies added.")
        else:
            print(f"  Batch {i // chunk_size + 1} failed: {resp.status_code} {resp.text}")

    print(f"\nDone. {total_sent}/{len(to_add)} new game(s) added to your ITAD collection.")


# ---------------------------------------------------------------------------
# Main transform + upload pipeline
# ---------------------------------------------------------------------------

def transform_library(input_file, output_file, client_id, client_secret):
    # 1. Load JSON
    with open(input_file, 'r') as f:
        data = json.load(f)
    print("Reading game list...")

    # 2. Normalize to a list of game objects
    if isinstance(data, dict) and 'library' in data:
        games = data['library']
    elif isinstance(data, list):
        games = data
    else:
        raise ValueError("Unexpected JSON structure: expected list or dict with 'library' key.")
    print("Normalizing game list...")

    # 3. Build ITAD skeleton
    itad_format = {
        "version": "03",
        "data": [
            {
                "group": "epicmanualimport",
                "public": False,
                "games": []
            }
        ]
    }

    # 4. Pull list of all game titles from legendary library
    gamedb = []
    for game in games:
        gamedb.append(game.get('app_title'))

    # 5. Lookup IsThereAnyDeal IDs for each game
    url = 'https://api.isthereanydeal.com/lookup/id/title/v1'
    print("Looking up game IDs...")
    response = requests.post(url, json=gamedb)
    response.raise_for_status()

    # 6. Transform each game
    itaddata  = response.json()
    game_ids  = []  # collect resolved ITAD UUIDs for the collection upload

    for game in games:
        title = (
            game.get('app_title')
            or game.get('metadata', {}).get('title', '')
            or game.get('metadata', {}).get('description', '')
        )

        game_id = itaddata.get(title)  # None if not found
        game_ids.append(game_id)

        itad_format['data'][0]['games'].append({
            "id":        game_id,
            "title":     title,
            "platforms": 0,
            "playtime":  0,
        })

    # 7. Write out the transformed JSON
    with open(output_file, 'w') as f:
        json.dump(itad_format, f, indent=2)
    print(f"Transformed library written to '{output_file}'.")

    # 8. Authorize via OAuth (Authorization Code + PKCE)
    print("\n--- Step 8: OAuth Authorization ---")
    access_token = get_oauth_token(client_id, client_secret)

    # 9. Add new games to collection as copies, skipping duplicates
    print("--- Step 9: Uploading to ITAD Collection ---")

    # 9a. Fetch existing imported copies to detect duplicates
    already_imported = get_existing_import_ids(access_token)

    # 9b. Determine new games only (skip if all already present)
    new_game_ids = [gid for gid in game_ids if gid and gid not in already_imported]
    if not new_game_ids:
        print("No new games to add. Collection is already up to date.")
        return

    # 9c. Look up the Epic Games Store shop ID
    egs_shop_id = get_egs_shop_id()

    # 9d. POST copies for new games
    upload_copies(game_ids, already_imported, egs_shop_id, access_token)


if __name__ == '__main__':
    print("""
=======================================================
  EGS -> IsThereAnyDeal Collection Importer
=======================================================

SETUP (one-time):
  1. Register an app at https://isthereanydeal.com/apps/my/
  2. Set the OAuth redirect URI to: http://localhost:8000/callback
  3. Copy your Client ID and Client Secret from the app page.

USAGE:
  - Place your Legendary library export as 'legendary_library.json'
    in the same directory as this script.
  - Run this script and enter your credentials when prompted.
  - Your browser will open for ITAD authorization.
  - After approving, your games will be uploaded to your collection.

=======================================================
""")

    CLIENT_ID     = input("Enter your ITAD Client ID:     ").strip()
    CLIENT_SECRET = input("Enter your ITAD Client Secret: ").strip()

    if not CLIENT_ID or not CLIENT_SECRET:
        print("Error: Client ID and Client Secret are required.")
        exit(1)

    transform_library(
        'legendary_library.json',
        'transformed_legendary_library.json',
        CLIENT_ID,
        CLIENT_SECRET,
    )
