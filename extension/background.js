const WORK_DOMAIN = "@thoughtworks.com"; // <-- Change to your company domain if needed
const LOCAL_API = "http://127.0.0.1:54321/browser-state";

async function getProfileType() {
  const stored = await chrome.storage.local.get("manualProfile");
  if (stored.manualProfile) return stored.manualProfile;

  try {
    const info = await chrome.identity.getProfileUserInfo({ accountStatus: "ANY" });
    if (info.email && info.email.endsWith(WORK_DOMAIN)) return "Work";
    if (info.email) return "Personal";
  } catch (_) {}
  return "Unclassified";
}

async function sendActiveTab() {
  try {
    const [tab] = await chrome.tabs.query({ active: true, lastFocusedWindow: true });
    if (!tab || !tab.url || !tab.url.startsWith("http")) return;

    const domain = new URL(tab.url).hostname.replace(/^www\./, "");
    const profile = await getProfileType();

    await fetch(LOCAL_API, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ domain, profile })
    });
  } catch (_) {
    // Python app is not running yet; fail silently
  }
}

// 1. Trigger when switching tabs
chrome.tabs.onActivated.addListener(() => {
  sendActiveTab();
});

// 2. Trigger when navigating to a new URL in the active tab
chrome.tabs.onUpdated.addListener((tabId, changeInfo, tab) => {
  if (tab.active && changeInfo.url) {
    sendActiveTab();
  }
});

// 3. Trigger when switching windows or leaving the browser
chrome.windows.onFocusChanged.addListener(async (windowId) => {
  if (windowId === chrome.windows.WINDOW_ID_NONE) {
    try {
      await fetch(LOCAL_API, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ domain: "unknown", profile: "Private/Untracked" })
      });
    } catch (_) {}
  } else {
    sendActiveTab();
  }
});
