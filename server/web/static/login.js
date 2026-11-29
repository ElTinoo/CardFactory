const form = document.getElementById("login-form");
const msg = document.getElementById("msg");
const button = document.getElementById("submit");

form.addEventListener("submit", async (e) => {
  e.preventDefault();
  button.disabled = true;
  msg.textContent = "";
  try {
    const r = await fetch("/api/auth/login", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ password: document.getElementById("password").value }),
    });
    if (r.ok) { location.href = "/"; return; }
    if (r.status === 429) msg.textContent = `Trop d'essais. Réessaie dans ${r.headers.get("Retry-After")} s.`;
    else if (r.status === 401) msg.textContent = "Mot de passe incorrect.";
    else if (r.status === 503) msg.textContent = "Interface non configurée (APP_PASSWORD_HASH).";
    else msg.textContent = `Erreur ${r.status}.`;
  } catch {
    msg.textContent = "Serveur injoignable.";
  }
  button.disabled = false;
});
