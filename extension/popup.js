async function setProfile(type) {
  await chrome.storage.local.set({ manualProfile: type });
  document.getElementById("status").textContent = `Saved as: ${type}`;
}

document.getElementById("work").onclick = () => setProfile("Work");
document.getElementById("personal").onclick = () => setProfile("Personal");
