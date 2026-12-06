self.addEventListener("push", (e) => {
  let data = {};
  if (e.data) {
    try {
      data = e.data.json();
    } catch (_) {
      data = { body: e.data.text() };
    }
  }
  e.waitUntil(
    self.registration.showNotification(data.title || "☀️ Quick check-in", {
      body: data.body || "What are you up to? 🌅",
      icon: "icon-192.png",
      data: { url: data.url || "./" }
    })
  );
});

self.addEventListener("notificationclick", (e) => {
  e.notification.close();
  const rawUrl = (e.notification.data && e.notification.data.url) || "./";

  // Extract ?token=... or ?id=... if reminder_checker sent the Streamlit URL
  let launchUrl = "./";
  try {
    const parsed = new URL(rawUrl, self.location.href);
    const token = parsed.searchParams.get("token");
    const uid = parsed.searchParams.get("id");
    if (token) launchUrl = `./?token=${encodeURIComponent(token)}`;
    else if (uid) launchUrl = `./?id=${encodeURIComponent(uid)}`;
  } catch (_) {}

  const fullPwaUrl = new URL(launchUrl, self.registration.scope).href;

  e.waitUntil(
    clients.matchAll({ type: "window", includeUncontrolled: true }).then((winList) => {
      for (const client of winList) {
        if (client.url.startsWith(self.registration.scope) && "focus" in client) {
          client.navigate(fullPwaUrl);
          return client.focus();
        }
      }
      return clients.openWindow(fullPwaUrl);
    })
  );
});