import os
import json
import plistlib
import re
import sqlite3
import subprocess
import threading
from datetime import date
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import requests
import rumps
from AppKit import NSWorkspace
from Quartz import CGEventSourceSecondsSinceLastEventType, kCGEventSourceStateHIDSystemState
from dotenv import load_dotenv

load_dotenv()

# ==========================================
# CONFIGURATION (Public keys only — safe for workers)
# ==========================================
SUPABASE_URL = os.getenv("SUPABASE_URL")
SUPABASE_PUBLISHABLE_KEY = os.getenv("SUPABASE_PUBLISHABLE_KEY")

POLL_SECONDS = 5

AUTO_WORK_DEV = {"public.app-category.developer-tools"}
AUTO_WORK_GEN = {
    "public.app-category.productivity",
    "public.app-category.business",
    "public.app-category.graphics-design",
    "public.app-category.utilities",
}
AUTO_NON_WORK = {
    "public.app-category.games",
    "public.app-category.entertainment",
    "public.app-category.music",
    "public.app-category.video",
    "public.app-category.social-networking",
    "public.app-category.news",
}

CONFIG_DIR = Path.home() / ".worktracker"
CONFIG_FILE = CONFIG_DIR / "config.json"
DB_FILE = CONFIG_DIR / "worktime.db"
CONFIG_DIR.mkdir(exist_ok=True)

browser_state = {"domain": "unknown", "profile": "Private/Untracked"}
remote_rules = {"app": {}, "domain": {}}
app_meta_cache = {}

# --- LOCAL SQLITE BUFFER ---
conn = sqlite3.connect(DB_FILE, check_same_thread=False)
conn.execute("""
    CREATE TABLE IF NOT EXISTS logs (
        day TEXT, app TEXT, profile TEXT, domain TEXT, category TEXT, seconds INTEGER,
        PRIMARY KEY (day, app, profile, domain, category)
    )
""")
conn.commit()


# --- LOCAL RECEIVER FOR CHROME / BRAVE EXTENSION ---
class BrowserHandler(BaseHTTPRequestHandler):
    def do_POST(self):
        if self.path == "/browser-state":
            length = int(self.headers.get("Content-Length", 0))
            data = json.loads(self.rfile.read(length))
            browser_state["domain"] = data.get("domain", "unknown")
            browser_state["profile"] = data.get("profile", "Private/Untracked")
            self.send_response(200)
            self.end_headers()

    def log_message(self, *args):
        pass


# --- INTELLIGENT METADATA & MEETING DETECTORS ---
def get_app_metadata(active_app):
    """Inspects macOS Info.plist once per app to detect browsers and Apple categories."""
    bundle_id = active_app.bundleIdentifier() or active_app.localizedName()
    if bundle_id in app_meta_cache:
        return app_meta_cache[bundle_id]

    is_browser = False
    auto_cat, auto_idle = "Unclassified", 60

    try:
        bundle_url = active_app.bundleURL()
        if bundle_url:
            plist_path = Path(bundle_url.path()) / "Contents" / "Info.plist"
            if plist_path.exists():
                with open(plist_path, "rb") as f:
                    info = plistlib.load(f)

                for url_type in info.get("CFBundleURLTypes", []):
                    schemes = [s.lower() for s in url_type.get("CFBundleURLSchemes", [])]
                    if "https" in schemes:
                        is_browser = True
                        break

                cat = info.get("LSApplicationCategoryType", "")
                if cat in AUTO_WORK_DEV:
                    auto_cat, auto_idle = "Work", 300
                elif cat in AUTO_WORK_GEN:
                    auto_cat, auto_idle = "Work", 60
                elif cat in AUTO_NON_WORK or "games" in cat:
                    auto_cat, auto_idle = "Non-Work", 60
    except Exception:
        pass

    result = (is_browser, auto_cat, auto_idle)
    app_meta_cache[bundle_id] = result
    return result


def is_meeting_active():
    """Universal meeting detection via macOS display-sleep assertions."""
    try:
        out = subprocess.run(
            ["pmset", "-g", "assertions"], capture_output=True, text=True, timeout=2
        ).stdout
        return bool(re.search(r"PreventUserIdleDisplaySleep\s+1", out))
    except Exception:
        return False


def classify_waterfall(app_name, is_browser, auto_cat, auto_idle, profile, domain):
    """3-Layer Waterfall: 1. Supabase org_rules -> 2. Browser Profile / macOS Info.plist -> 3. Unclassified."""
    if is_browser:
        if profile != "Work":
            return "Non-Work", 60
        if domain in remote_rules["domain"]:
            r = remote_rules["domain"][domain]
            return r["category"], r["idle_timeout"]
        return "Work", 60

    if app_name in remote_rules["app"]:
        r = remote_rules["app"][app_name]
        return r["category"], r["idle_timeout"]

    return auto_cat, auto_idle


def load_user_config():
    if CONFIG_FILE.exists():
        data = json.loads(CONFIG_FILE.read_text())
        if "invite_token" in data:
            return data
    return None


# --- MENU BAR APPLICATION ---
class WorkTrackerApp(rumps.App):
    def __init__(self):
        super().__init__("⚪ Paused")
        self.tracking = False
        self.user = load_user_config()
        self.toggle_btn = rumps.MenuItem("Start Work", callback=self.toggle_tracking)
        self.menu = [
            self.toggle_btn,
            rumps.MenuItem("View Today's Summary", callback=self.show_summary),
            rumps.MenuItem("Sync Now", callback=self.sync_to_supabase),
            rumps.MenuItem("Setup / Change Invite Token", callback=self.prompt_onboarding),
        ]
        threading.Thread(
            target=lambda: HTTPServer(("127.0.0.1", 54321), BrowserHandler).serve_forever(),
            daemon=True,
        ).start()
        self.fetch_rules(None)

    def prompt_onboarding(self, _):
        script = (
            'display dialog "Paste the Invite Token provided by your manager:" '
            'default answer "" with title "WorkTracker Onboarding" '
            'buttons {"Cancel", "Connect"} default button "Connect"'
        )
        res = subprocess.run(["osascript", "-e", script], capture_output=True, text=True)
        if res.returncode != 0:
            return

        token = res.stdout.split("text returned:")[-1].strip()
        if not token:
            return

        try:
            r = requests.post(
                f"{SUPABASE_URL}/rest/v1/rpc/verify_invite_token",
                headers={"apikey": SUPABASE_PUBLISHABLE_KEY, "Content-Type": "application/json"},
                json={"p_token": token},
                timeout=5,
            )
            users = r.json()
            if r.status_code != 200 or not isinstance(users, list) or not users:
                rumps.alert("Invalid Token", "No freelancer found with that invite token.")
                return
            self.user = {**users[0], "invite_token": token}
            CONFIG_FILE.write_text(json.dumps(self.user))
            rumps.alert("Connected!", f"Welcome, {self.user['name']}. Click 'Start Work' to begin.")
        except Exception as e:
            rumps.alert("Connection Error", str(e))

    @rumps.timer(900)  # Refresh org rules every 15 minutes
    def fetch_rules(self, _):
        try:
            r = requests.get(
                f"{SUPABASE_URL}/rest/v1/org_rules",
                params={"select": "*"},
                headers={"apikey": SUPABASE_PUBLISHABLE_KEY},
                timeout=5,
            )
            if r.status_code == 200:
                new_rules = {"app": {}, "domain": {}}
                for row in r.json():
                    new_rules[row["match_type"]][row["pattern"]] = {
                        "category": row["category"],
                        "idle_timeout": row["idle_timeout"],
                    }
                remote_rules.update(new_rules)
        except Exception:
            pass

    def toggle_tracking(self, sender):
        if not self.user:
            self.prompt_onboarding(None)
            if not self.user:
                return
        self.tracking = not self.tracking
        if self.tracking:
            self.title = "🟢 Tracking"
            sender.title = "Stop Work"
        else:
            self.title = "⚪ Paused"
            sender.title = "Start Work"
            self.sync_to_supabase(None)

    @rumps.timer(POLL_SECONDS)
    def poll_activity(self, _):
        if not self.tracking or not self.user:
            return

        active = NSWorkspace.sharedWorkspace().frontmostApplication()
        if not active:
            return

        app_name = active.localizedName()
        is_browser, auto_cat, auto_idle = get_app_metadata(active)

        profile, domain = ("-", "-")
        if is_browser:
            profile = browser_state["profile"]
            domain = browser_state["domain"] if profile == "Work" else "-"

        category, idle_limit = classify_waterfall(
            app_name, is_browser, auto_cat, auto_idle, profile, domain
        )
        idle_sec = CGEventSourceSecondsSinceLastEventType(
            kCGEventSourceStateHIDSystemState, 0xFFFFFFFF
        )

        if idle_sec > idle_limit and not is_meeting_active():
            return

        today = str(date.today())
        conn.execute(
            """
            INSERT INTO logs (day, app, profile, domain, category, seconds)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(day, app, profile, domain, category)
            DO UPDATE SET seconds = seconds + excluded.seconds
            """,
            (today, app_name, profile, domain, category, POLL_SECONDS),
        )
        conn.commit()

    @rumps.timer(300)  # Auto-sync every 5 minutes
    def auto_sync(self, _):
        if self.tracking:
            self.sync_to_supabase(None)

    def sync_to_supabase(self, _):
        if not self.user or "invite_token" not in self.user:
            return
        today = str(date.today())
        rows = conn.execute(
            "SELECT day, app, profile, domain, category, seconds FROM logs WHERE day = ?",
            (today,),
        ).fetchall()
        if not rows:
            return

        payload = [
            {
                "day": r[0],
                "app": r[1],
                "profile": r[2],
                "domain": r[3],
                "category": r[4],
                "seconds": r[5],
            }
            for r in rows
        ]
        try:
            res = requests.post(
                f"{SUPABASE_URL}/rest/v1/rpc/sync_daily_logs",
                headers={"apikey": SUPABASE_PUBLISHABLE_KEY, "Content-Type": "application/json"},
                json={"p_token": self.user["invite_token"], "p_logs": payload},
                timeout=5,
            )
            print(f"[Sync] Status: {res.status_code}")
        except Exception as e:
            print(f"[Sync Failed] {e}")

    def show_summary(self, _):
        today = str(date.today())
        rows = conn.execute(
            "SELECT app, profile, domain, category, seconds FROM logs WHERE day = ? ORDER BY seconds DESC",
            (today,),
        ).fetchall()
        if not rows:
            rumps.alert("Today's Summary", "No activity tracked yet.")
            return
        lines = [
            f"{r[3]} | {r[0]} ({r[1]} / {r[2]}): {r[4] // 60}m {r[4] % 60}s" for r in rows
        ]
        rumps.alert("Today's Summary", "\n".join(lines))


if __name__ == "__main__":
    WorkTrackerApp().run()
