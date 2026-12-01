(() => {
  "use strict";

  const $ = selector => document.querySelector(selector);
  const threadList = $("#threadList");
  const messagesEl = $("#messages");
  const messageInput = $("#messageInput");
  const authScreen = $("#authScreen");
  const toast = $("#toast");
  let user = null;
  let conversations = [];
  let activePeer = null;
  let messages = [];
  let lastMessageId = 0;
  let pollTimer = null;
  let toastTimer = null;
  let requestPending = false;

  function escapeHtml(value) {
    return String(value).replace(/[&<>"']/g, character => ({
      "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"
    }[character]));
  }

  async function api(path, options = {}) {
    if (location.protocol === "file:") {
      throw new Error("Open Threadline through its server: run `python3 server.py`, then visit http://127.0.0.1:8000. Opening index.html directly cannot create accounts.");
    }

    let response;
    try {
      response = await fetch(path, {
        credentials: "same-origin",
        ...options,
        headers: { ...(options.body ? { "Content-Type": "application/json" } : {}), ...options.headers }
      });
    } catch (error) {
      throw new Error("Could not reach the Threadline server. Start `python3 server.py` locally or check that the deployed app server is running.");
    }

    const responseText = await response.text();
    let result;
    try {
      result = JSON.parse(responseText);
    } catch {
      throw new Error("The website loaded without its Threadline account server. Deploy the Python server with the website, or run `python3 server.py` and open http://127.0.0.1:8000.");
    }
    if (!response.ok) throw new Error(result.error || `Request failed (${response.status}).`);
    return result;
  }

  function showToast(message) {
    toast.textContent = message;
    toast.classList.add("show");
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => toast.classList.remove("show"), 4200);
  }

  function setAuthMode(mode) {
    const registering = mode === "register";
    $("#loginForm").hidden = registering;
    $("#registerForm").hidden = !registering;
    $("#loginTab").classList.toggle("active", !registering);
    $("#loginTab").setAttribute("aria-selected", String(!registering));
    $("#registerTab").classList.toggle("active", registering);
    $("#registerTab").setAttribute("aria-selected", String(registering));
    $("#authHeading").textContent = registering ? "Make your account" : "Your conversations, together";
    $(".auth-copy").textContent = registering
      ? "Create an account to chat with friends. Share your account email so they can find you."
      : "Sign in to chat with friends who use this app. New here? Create an account.";
    $("#loginStatus").textContent = "";
    $("#registerStatus").textContent = "";
  }

  function initials(name) {
    return name.split(/\s+/).filter(Boolean).slice(0, 2).map(part => part[0]).join("").toUpperCase() || "?";
  }

  function formatTime(seconds) {
    return new Date(seconds * 1000).toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
  }

  function selectedPeer() {
    if (!activePeer) return null;
    return conversations.find(item => item.id === activePeer.id) || activePeer;
  }

  function renderThreads() {
    const query = $("#searchInput").value.trim().toLowerCase();
    const items = [...conversations];
    if (activePeer && !items.some(item => item.id === activePeer.id)) items.unshift(activePeer);
    const filtered = items.filter(item =>
      `${item.name} ${item.email} ${item.last_message || ""}`.toLowerCase().includes(query)
    );
    threadList.innerHTML = filtered.map(item => `<button type="button" class="thread${item.id === activePeer?.id ? " active" : ""}" role="listitem" data-id="${item.id}">
      <span class="avatar">${escapeHtml(initials(item.name))}</span>
      <span class="thread-copy">
        <span class="thread-top"><span class="thread-name">${escapeHtml(item.name)}</span><span class="thread-time">${item.last_at ? escapeHtml(formatTime(item.last_at)) : ""}</span></span>
        <span class="thread-preview">${escapeHtml(item.last_message || item.email)}</span>
      </span>
    </button>`).join("");
    threadList.querySelectorAll(".thread").forEach(button => button.addEventListener("click", () => {
      const peer = items.find(item => item.id === Number(button.dataset.id));
      if (peer) selectPeer(peer);
    }));
  }

  function renderHeader() {
    const peer = selectedPeer();
    $("#personHeader").innerHTML = peer
      ? `<span class="avatar">${escapeHtml(initials(peer.name))}</span><div><div class="person-name">${escapeHtml(peer.name)}</div><div class="person-address">${escapeHtml(peer.email)}</div></div>`
      : `<span class="avatar">TL</span><div><div class="person-name">No conversation selected</div><div class="person-address">Start a conversation to message a friend</div></div>`;
  }

  function renderMessages() {
    const peer = selectedPeer();
    if (!peer) {
      messagesEl.innerHTML = `<div class="empty-state"><div class="empty-icon">✉</div><h2>Start a conversation</h2><p>Use the + button to find a friend by the email address on their Threadline account.</p></div>`;
      return;
    }
    if (!messages.length) {
      messagesEl.innerHTML = `<div class="empty-state"><div class="empty-icon">✉</div><h2>Say hello to ${escapeHtml(peer.name.split(" ")[0])}</h2><p>Messages sent here will be delivered to their Threadline account over the internet.</p></div>`;
      return;
    }
    messagesEl.innerHTML = `<div class="day-divider"><span>Messages</span></div>` + messages.map(message => {
      const mine = message.sender_id === user.id;
      return `<div class="bubble-row${mine ? " mine" : ""}"><div class="bubble">${escapeHtml(message.body).replace(/\n/g, "<br>")}</div><span class="message-meta">${escapeHtml(formatTime(message.created_at))}</span></div>`;
    }).join("");
    messagesEl.scrollTop = messagesEl.scrollHeight;
  }

  function render() {
    renderThreads();
    renderHeader();
    renderMessages();
    const ready = Boolean(user && activePeer);
    messageInput.disabled = !ready || requestPending;
    $("#sendButton").disabled = !ready || requestPending;
    $("#sendButton").title = ready ? "Send message" : "Choose a conversation first";
  }

  function showApp(account) {
    user = account;
    $("#accountAvatar").textContent = initials(user.name);
    $("#accountName").textContent = user.name;
    $("#accountEmail").textContent = user.email;
    authScreen.hidden = true;
    $("#searchInput").value = "";
    loadConversations().catch(handleError);
    clearInterval(pollTimer);
    pollTimer = setInterval(poll, 2500);
  }

  async function loadConversations() {
    const result = await api("/api/conversations");
    conversations = result.conversations;
    if (activePeer) {
      const updated = conversations.find(item => item.id === activePeer.id);
      if (updated) activePeer = updated;
    }
    if (!activePeer && conversations.length) {
      activePeer = conversations[0];
      messages = [];
      lastMessageId = 0;
      await loadMessages();
    } else {
      render();
    }
  }

  async function loadMessages() {
    if (!activePeer) return;
    const result = await api(`/api/messages?with=${encodeURIComponent(activePeer.id)}&after=${lastMessageId}`);
    if (result.messages.length) {
      messages.push(...result.messages);
      lastMessageId = result.messages[result.messages.length - 1].id;
    }
    render();
  }

  async function poll() {
    if (!user || requestPending) return;
    try {
      const result = await api("/api/conversations");
      conversations = result.conversations;
      if (activePeer) {
        const updated = conversations.find(item => item.id === activePeer.id);
        if (updated) activePeer = updated;
        await loadMessages();
      } else {
        render();
      }
    } catch (error) {
      if (error.message.includes("sign in")) {
        clearInterval(pollTimer);
        user = null;
        authScreen.hidden = false;
        setAuthMode("login");
      } else {
        console.error("Could not refresh conversations:", error);
      }
    }
  }

  async function selectPeer(peer) {
    activePeer = peer;
    messages = [];
    lastMessageId = 0;
    render();
    try {
      await loadMessages();
      messageInput.focus();
    } catch (error) {
      handleError(error);
    }
  }

  function handleError(error) {
    console.error("Threadline request failed:", error);
    showToast(error.message || "The request failed. Please try again.");
  }

  async function submitAuth(event, mode) {
    event.preventDefault();
    const form = event.currentTarget;
    const status = mode === "register" ? $("#registerStatus") : $("#loginStatus");
    const button = form.querySelector(".auth-submit");
    const payload = Object.fromEntries(new FormData(form).entries());
    status.textContent = "";
    button.disabled = true;
    try {
      const result = await api(`/api/${mode}`, { method: "POST", body: JSON.stringify(payload) });
      form.reset();
      showApp(result.user);
    } catch (error) {
      status.textContent = error.message;
    } finally {
      button.disabled = false;
    }
  }

  async function openConversationForm() {
    $("#modalContent").innerHTML = `<h2 id="modalTitle">Find a friend</h2>
      <p>Enter the email address they used to register. They need a Threadline account first.</p>
      <form class="modal-form" id="findUserForm">
        <label for="friendEmail">Friend’s account email</label>
        <input id="friendEmail" name="email" type="email" required autocomplete="email" placeholder="friend@example.com">
        <div class="modal-error" id="findUserError" role="alert"></div>
      </form>`;
    $("#modalActions").innerHTML = `<button type="button" id="cancelModal">Cancel</button><button type="submit" class="primary" form="findUserForm">Find account</button>`;
    $("#modalBackdrop").classList.add("open");
    $("#cancelModal").addEventListener("click", closeModal);
    $("#findUserForm").addEventListener("submit", async event => {
      event.preventDefault();
      const input = $("#friendEmail");
      const button = $("#modalActions .primary");
      const errorEl = $("#findUserError");
      button.disabled = true;
      errorEl.textContent = "";
      try {
        const result = await api("/api/users/find", { method: "POST", body: JSON.stringify({ email: input.value }) });
        closeModal();
        await selectPeer(result.user);
      } catch (error) {
        errorEl.textContent = error.message;
      } finally {
        button.disabled = false;
      }
    });
    $("#friendEmail").focus();
  }

  function closeModal() {
    $("#modalBackdrop").classList.remove("open");
  }

  async function sendMessage(event) {
    event.preventDefault();
    const peer = selectedPeer();
    const body = messageInput.value.trim();
    if (!peer || !body || requestPending) return;
    requestPending = true;
    render();
    try {
      await api("/api/messages", { method: "POST", body: JSON.stringify({ to: peer.id, body }) });
      messageInput.value = "";
      messageInput.style.height = "auto";
      await Promise.all([loadMessages(), loadConversations()]);
    } catch (error) {
      handleError(error);
    } finally {
      requestPending = false;
      render();
      messageInput.focus();
    }
  }

  $("#loginTab").addEventListener("click", () => setAuthMode("login"));
  $("#registerTab").addEventListener("click", () => setAuthMode("register"));
  $("#loginForm").addEventListener("submit", event => submitAuth(event, "login"));
  $("#registerForm").addEventListener("submit", event => submitAuth(event, "register"));
  $("#newContactButton").addEventListener("click", openConversationForm);
  $("#messageForm").addEventListener("submit", sendMessage);
  $("#searchInput").addEventListener("input", renderThreads);
  messageInput.addEventListener("input", () => {
    messageInput.style.height = "auto";
    messageInput.style.height = `${Math.min(messageInput.scrollHeight, 112)}px`;
  });
  messageInput.addEventListener("keydown", event => {
    if (event.key === "Enter" && !event.shiftKey) {
      event.preventDefault();
      $("#messageForm").requestSubmit();
    }
  });
  $("#signOutButton").addEventListener("click", async () => {
    try {
      await api("/api/logout", { method: "POST", body: "{}" });
      clearInterval(pollTimer);
      user = null;
      conversations = [];
      activePeer = null;
      messages = [];
      lastMessageId = 0;
      authScreen.hidden = false;
      setAuthMode("login");
      render();
    } catch (error) {
      handleError(error);
    }
  });
  $("#detailsButton").addEventListener("click", () => {
    const peer = selectedPeer();
    if (peer) showToast(`${peer.name} · ${peer.email}`);
  });
  $("#connectButton").addEventListener("click", () => showToast("Threadline messages are stored on this app’s server. This is not Apple Messages or end-to-end encrypted."));
  $("#modalBackdrop").addEventListener("click", event => { if (event.target === $("#modalBackdrop")) closeModal(); });
  document.addEventListener("keydown", event => { if (event.key === "Escape") closeModal(); });

  api("/api/me")
    .then(result => showApp(result.user))
    .catch(error => {
      if (!error.message.includes("sign in")) {
        console.error("Threadline account server unavailable:", error);
        $("#loginStatus").textContent = error.message;
      }
      authScreen.hidden = false;
    });
})();
