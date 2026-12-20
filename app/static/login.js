"use strict";

const form = document.getElementById("login-form");
const errorBox = document.getElementById("login-error");
const submit = document.getElementById("login-submit");

form.addEventListener("submit", async (ev) => {
  ev.preventDefault();
  submit.disabled = true;
  errorBox.hidden = true;
  try {
    const res = await fetch("api/login", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        username: document.getElementById("username").value,
        password: document.getElementById("password").value,
      }),
    });
    if (res.ok) {
      location.replace("./");
      return;
    }
    let msg = "Sign in failed";
    try { msg = (await res.json()).detail || msg; } catch { /* no body */ }
    errorBox.textContent = typeof msg === "string" ? msg : "Sign in failed";
    errorBox.hidden = false;
    form.classList.remove("shake");
    void form.offsetWidth;
    form.classList.add("shake");
    document.getElementById("password").select();
  } catch {
    errorBox.textContent = "Server not reachable";
    errorBox.hidden = false;
  } finally {
    submit.disabled = false;
  }
});
