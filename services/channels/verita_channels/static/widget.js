// Verita chat widget: <verita-chat api="https://..." token="..."></verita-chat>
// Shadow DOM so host-site styles never leak in or out. The host passes a short-lived signed
// identity token for its logged-in user; the widget never handles passwords or card data.
(() => {
  const css = `
    :host { position: fixed; right: 20px; bottom: 20px; z-index: 2147483000; font: 14px/1.45 system-ui, sans-serif;
      display: flex; flex-direction: column; align-items: flex-end; }
    .launcher { width: 56px; height: 56px; border-radius: 50%; border: 0; background: #1f3a5f; color: #fff;
      font-size: 22px; cursor: pointer; box-shadow: 0 4px 14px rgba(0,0,0,.2); }
    .panel { display: none; flex-direction: column; width: 360px; height: 520px; background: #fff;
      border-radius: 14px; box-shadow: 0 10px 36px rgba(0,0,0,.22); overflow: hidden; margin-bottom: 10px; }
    .panel.open { display: flex; }
    header { background: #1f3a5f; color: #fff; padding: 12px 14px; font-weight: 600; }
    header small { display: block; font-weight: 400; opacity: .8; }
    .log { flex: 1; overflow-y: auto; padding: 12px; background: #f6f7f9; }
    .msg { max-width: 82%; padding: 8px 11px; border-radius: 12px; margin: 6px 0; white-space: pre-wrap; }
    .me { background: #1f3a5f; color: #fff; margin-left: auto; border-bottom-right-radius: 4px; }
    .bot { background: #fff; border: 1px solid #e3e6ea; border-bottom-left-radius: 4px; }
    .proactive { border-left: 3px solid #2e7d32; }
    .src { display: block; font-size: 12px; margin-top: 4px; color: #4a5a6a; }
    .chip { display: inline-block; font-size: 11px; background: #eef2f6; border-radius: 10px; padding: 1px 8px;
      margin: 4px 4px 0 0; color: #33475b; }
    .buttons button { margin: 4px 6px 0 0; border: 1px solid #1f3a5f; background: #fff; color: #1f3a5f;
      border-radius: 14px; padding: 4px 10px; cursor: pointer; }
    form { display: flex; border-top: 1px solid #e3e6ea; }
    input { flex: 1; border: 0; padding: 12px; font: inherit; outline: none; }
    form button { border: 0; background: none; color: #1f3a5f; font-weight: 600; padding: 0 14px; cursor: pointer; }
    .typing { font-size: 12px; color: #6b7785; padding: 0 12px 6px; min-height: 16px; }`;

  class VeritaChat extends HTMLElement {
    connectedCallback() {
      this.api = (this.getAttribute("api") || "").replace(/\/$/, "");
      this.token = this.getAttribute("token") || "";
      const root = this.attachShadow({ mode: "open" });
      root.innerHTML = `<style>${css}</style>
        <div class="panel" part="panel">
          <header>${this.getAttribute("title") || "Support"}<small>AI assistant · a person is one tap away</small></header>
          <div class="log" aria-live="polite"></div><div class="typing"></div>
          <form><input placeholder="Type your message" maxlength="4000" aria-label="Message"><button>Send</button></form>
        </div>
        <button class="launcher" aria-label="Open chat">💬</button>`;
      this.panel = root.querySelector(".panel");
      this.log = root.querySelector(".log");
      this.typing = root.querySelector(".typing");
      this.input = root.querySelector("input");
      root.querySelector(".launcher").onclick = () => this.panel.classList.toggle("open");
      root.querySelector("form").onsubmit = (e) => { e.preventDefault(); this.send(this.input.value); };
      this.poll = setInterval(() => this.fetchEvents(), 5000);
    }
    disconnectedCallback() { clearInterval(this.poll); }

    add(text, who, extra = {}) {
      const div = document.createElement("div");
      div.className = `msg ${who}` + (extra.proactive ? " proactive" : "");
      div.textContent = text;
      for (const d of (extra.meta && extra.meta.decisions) || []) {
        const c = document.createElement("span"); c.className = "chip";
        c.textContent = d.state.replace(/_/g, " "); div.appendChild(c);
      }
      if (extra.citations && extra.citations.length) {
        const s = document.createElement("span"); s.className = "src";
        s.textContent = "Source: " + extra.citations.map((c) => c.title).join(", "); div.appendChild(s);
      }
      if (extra.buttons && extra.buttons.length) {
        const b = document.createElement("div"); b.className = "buttons";
        for (const [id, title] of extra.buttons) {
          const btn = document.createElement("button"); btn.textContent = title;
          btn.onclick = () => this.send(id === "resend_otp" ? "resend code" : title); b.appendChild(btn);
        }
        div.appendChild(b);
      }
      this.log.appendChild(div);
      this.log.scrollTop = this.log.scrollHeight;
    }
    render(messages) { for (const m of messages) this.add(m.text, "bot", m); }

    async call(path, opts = {}) {
      const res = await fetch(this.api + path, { ...opts, headers: { "Content-Type": "application/json",
        Authorization: "Bearer " + this.token, ...(opts.headers || {}) } });
      if (!res.ok) throw new Error(res.status);
      return res.json();
    }
    async send(text) {
      text = (text || "").trim();
      if (!text) return;
      this.input.value = "";
      // One-time codes are shown masked on screen; they go to the server, never to the model.
      this.add(/^\d{6}$/.test(text) ? "••••••" : text, "me");
      this.typing.textContent = "Checking…";
      try { this.render((await this.call("/v1/widget/messages", { method: "POST", body: JSON.stringify({ text }) })).messages); }
      catch (e) { this.add("Sorry, something went wrong. Please try again.", "bot"); }
      finally { this.typing.textContent = ""; }
    }
    async fetchEvents() {
      try { this.render((await this.call("/v1/widget/events")).messages); } catch (e) { /* offline; retry */ }
    }
  }
  customElements.define("verita-chat", VeritaChat);
})();
