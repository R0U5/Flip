#!/usr/bin/env python3
"""Grab your app.citrus.fyi API token into config.json - zero thinking needed.

Easiest:   python3 get_citrus_auth.py
           (opens the shop, you paste ONE line into the browser console,
            the token lands in config.json automatically)

Fallback:  python3 get_citrus_auth.py --paste
           (paste anything containing the token - the Authorization header
            from DevTools, a curl command, whatever - then an empty line)

The token is a JWT that lasts about 7 days; rerun this when the bot says
it expired. Stdlib only.
"""

import base64
import http.server
import json
import os
import re
import sys
import time
import urllib.request
import webbrowser

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_FILE = os.path.join(SCRIPT_DIR, "config.json")
PORT = 3456
JWT_RE = re.compile(r"eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+")

SNIPPET = (
    "(async()=>{const o={c:document.cookie,s:{}};"
    "for(const st of[localStorage,sessionStorage])"
    "for(let i=0;i<st.length;i++){const k=st.key(i),v=st.getItem(k)||'';"
    "if(v.includes('eyJ'))o.s[k]=v}"
    "try{await fetch('http://127.0.0.1:%d/',{method:'POST',mode:'no-cors',"
    "body:JSON.stringify(o)});console.log('%%cSent to the farm bot helper - "
    "check the terminal!','color:green;font-weight:bold')}"
    "catch(e){console.log('Could not reach the helper. Copy the next line "
    "and use --paste mode:');console.log(JSON.stringify(o))}})()"
) % PORT


def jwt_payload(token):
    try:
        part = token.split(".")[1]
        part += "=" * (-len(part) % 4)
        return json.loads(base64.urlsafe_b64decode(part))
    except Exception:
        return {}


def pick_token(text):
    """Best JWT in the text: unexpired, furthest expiry wins."""
    best, best_exp = None, 0
    for tok in set(JWT_RE.findall(text)):
        exp = jwt_payload(tok).get("exp", 0)
        if exp > time.time() and exp > best_exp:
            best, best_exp = tok, exp
    return best


def verify(token):
    req = urllib.request.Request(
        "https://app.citrus.fyi/api/oranges/me?platform=twitch&realm=subathon",
        headers={"Authorization": f"Bearer {token}",
                 "Accept": "application/json",
                 "User-Agent": "Mozilla/5.0"})
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status == 200
    except Exception as e:
        print(f"  (verification request failed: {e})")
        return None  # unknown - save anyway


def save(token):
    cfg = {}
    if os.path.exists(CONFIG_FILE):
        with open(CONFIG_FILE, encoding="utf-8") as f:
            cfg = json.load(f)
    cit = dict(cfg.get("citrus") or {})
    cit["auth_header"] = f"Bearer {token}"
    cit["enabled"] = True
    cit.setdefault("powerups", ["golden_seeds", "fertilizer"])
    cfg["citrus"] = cit
    with open(CONFIG_FILE, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2)
    exp = jwt_payload(token).get("exp")
    when = (time.strftime("%A %Y-%m-%d %H:%M", time.localtime(exp))
            if exp else "unknown")
    print()
    print("=" * 60)
    print("  DONE. Token saved to config.json (citrus.auth_header).")
    print(f"  It expires around: {when}")
    print("  Restart farm_bot.py and you're good.")
    print("=" * 60)


def finish(text):
    token = pick_token(text)
    if not token:
        print("No usable (unexpired) token found in that. Try --paste mode "
              "and include the 'authorization: Bearer eyJ...' line from "
              "DevTools > Network > any /api/ request > Request Headers.")
        sys.exit(1)
    ok = verify(token)
    if ok is False:
        print("Found a token but citrus.fyi rejected it (are you logged in "
              "on app.citrus.fyi in this browser?). Not saving.")
        sys.exit(1)
    save(token)


def paste_mode():
    print("Paste anything containing the token (Authorization header, curl "
          "command, console JSON...). Then press Enter on an empty line:")
    lines = []
    while True:
        try:
            line = input()
        except EOFError:
            break
        if not line.strip() and lines:
            break
        lines.append(line)
    finish("\n".join(lines))


def listen_mode():
    result = {}

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length", 0))
            result["body"] = self.rfile.read(min(length, 2_000_000)).decode(
                "utf-8", errors="replace")
            self.send_response(200)
            self.end_headers()

        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.end_headers()
            self.wfile.write(b"farm bot auth helper is running")

        def log_message(self, *args):
            pass

    try:
        server = http.server.HTTPServer(("127.0.0.1", PORT), Handler)
    except OSError as e:
        sys.exit(f"Port {PORT} is busy ({e}). Close the other program or "
                 "use --paste mode.")
    print()
    print("Steps (2 minutes):")
    print("  1. A browser tab is opening at https://app.citrus.fyi/shop")
    print("     - make sure you're logged in there.")
    print("  2. Press F12, click the 'Console' tab.")
    print("  3. Paste this whole line and press Enter:")
    print()
    print(SNIPPET)
    print()
    print("  (If pasting is blocked, type 'allow pasting' in the console "
          "first - Chrome asks that once.)")
    print()
    print("Waiting up to 5 minutes for the browser...")
    webbrowser.open("https://app.citrus.fyi/shop")
    server.timeout = 5
    deadline = time.time() + 300
    while "body" not in result and time.time() < deadline:
        server.handle_request()
    server.server_close()
    if "body" not in result:
        sys.exit("Nothing arrived. Run again, or use --paste mode.")
    finish(result["body"])


if __name__ == "__main__":
    if "--paste" in sys.argv[1:]:
        paste_mode()
    else:
        listen_mode()
