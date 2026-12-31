(() => {
  "use strict";

  const API_BASE = location.pathname.startsWith("/pro") ? "/pro-api" : "";
  const $ = (id) => document.getElementById(id);

  let config = null;
  let me = null;
  let activeInvoiceId = null;
  let pollTimer = null;
  let countdownTimer = null;
  let toastTimer = null;
  let selectedDays = 1;
  let generatedCode = null;
  let generatedCodeExpires = null;

  const STATUS_LABELS = {
    pending: "Ожидает",
    paid: "Оплачено",
    expired: "Истёк",
    cancelled: "Отменён",
  };

  const kyivFmt = new Intl.DateTimeFormat("ru-RU", {
    timeZone: "Europe/Kyiv",
    day: "2-digit",
    month: "2-digit",
    year: "numeric",
    hour: "2-digit",
    minute: "2-digit",
  });

  function esc(v) {
    return String(v ?? "").replace(/[&<>"']/g, (ch) => ({
      "&": "&amp;",
      "<": "&lt;",
      ">": "&gt;",
      '"': "&quot;",
      "'": "&#39;",
    }[ch]));
  }

  function fmtDate(iso) {
    if (!iso) return "—";
    const d = new Date(iso);
    if (Number.isNaN(d.getTime())) return "—";
    return kyivFmt.format(d);
  }

  function shortTx(tx) {
    if (!tx) return "—";
    return tx.length > 16 ? `${tx.slice(0, 10)}…${tx.slice(-6)}` : tx;
  }

  function sleep(ms) {
    return new Promise((r) => setTimeout(r, ms));
  }

  async function api(path, options = {}) {
    const opts = { credentials: "same-origin", ...options };
    opts.headers = { ...(options.headers || {}) };
    if (opts.body && typeof opts.body !== "string") {
      opts.body = JSON.stringify(opts.body);
      opts.headers["Content-Type"] = "application/json";
    }
    let res;
    try {
      res = await fetch(API_BASE + path, opts);
    } catch (e) {
      const err = new Error("Нет соединения с сервером. Проверьте интернет и повторите.");
      err.code = "network";
      throw err;
    }
    let data = null;
    try {
      data = await res.json();
    } catch (e) {
      data = null;
    }
    if (!res.ok) {
      const err = new Error((data && (data.message || data.error)) || `HTTP ${res.status}`);
      err.code = data && data.error;
      err.status = res.status;
      throw err;
    }
    return data;
  }

  function toast(message, kind = "") {
    const el = $("toast");
    if (!el) return;
    el.textContent = message;
    el.className = `toast ${kind}`.trim();
    el.classList.remove("hidden");
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => el.classList.add("hidden"), 4500);
  }

  function showView(name) {
    $("loading-view").classList.toggle("hidden", name !== "loading");
    $("auth-view").classList.toggle("hidden", name !== "auth");
    $("app-view").classList.toggle("hidden", name !== "app");
  }

  function setAuthNote(text) {
    const el = $("auth-note");
    if (!text) {
      el.classList.add("hidden");
      return;
    }
    el.textContent = text;
    el.classList.remove("hidden");
  }

  function setGlobalNotice(text) {
    const el = $("global-notice");
    if (!text) {
      el.classList.add("hidden");
      return;
    }
    el.textContent = text;
    el.classList.remove("hidden");
  }

  function stopTimers() {
    if (pollTimer) {
      clearInterval(pollTimer);
      pollTimer = null;
    }
    if (countdownTimer) {
      clearInterval(countdownTimer);
      countdownTimer = null;
    }
  }

  function selectDays(value) {
    const days = Math.max(1, Math.min(config ? config.max_days : 365, parseInt(value, 10) || 1));
    selectedDays = days;
    $("days-input").value = String(days);
    document.querySelectorAll("#day-picker .day-chip").forEach((btn) => {
      btn.classList.toggle("selected", Number(btn.dataset.days) === days);
    });
  }

  function renderConfig() {
    const maxDays = config.max_days || 365;
    $("days-input").max = String(maxDays);
    const walletMissing = !config.wallet_configured;
    $("wallet-missing").classList.toggle("hidden", !walletMissing);
    $("create-invoice-btn").disabled = walletMissing;
    if (config.dev_mode) {
      $("dev-login").classList.remove("hidden");
    }
  }

  function renderUser(payload) {
    me = payload;
    const user = payload.user;
    const name = [user.first_name, user.last_name].filter(Boolean).join(" ") || user.username || `ID ${user.telegram_id}`;
    const initial = (name || "?").trim().charAt(0).toUpperCase() || "?";
    $("avatar").textContent = initial;
    $("user-name").textContent = name;
    $("user-handle").textContent = user.username ? `@${user.username} · TG ID ${user.telegram_id}` : `TG ID ${user.telegram_id}`;

    const pill = $("access-pill");
    if (user.active) {
      pill.className = "pill active";
      pill.textContent = "● PRO АКТИВЕН";
      $("access-message").textContent = `Доступ активен. Осталось суток: ${user.days_left}.`;
    } else {
      pill.className = "pill inactive";
      pill.textContent = "○ ДОСТУП НЕ АКТИВЕН";
      $("access-message").textContent = "Оплатите доступ в USDT BEP20 — сутки добавятся к текущему сроку.";
    }
    $("paid-until").textContent = user.paid_until ? fmtDate(user.paid_until) : "—";
    $("paid-until").title = user.paid_until || "";
    $("days-left").textContent = String(user.days_left || 0);

    renderHistory(payload.invoices || []);
    renderLicense(payload);

    if (!config.wallet_configured) {
      setGlobalNotice("Приём USDT ещё не настроен (не указан BEP20-кошелёк). Создание инвойсов временно недоступно.");
    } else {
      setGlobalNotice("");
    }
  }

  function shortId(value) {
    const s = String(value || "");
    return s.length > 18 ? `${s.slice(0, 10)}…${s.slice(-6)}` : (s || "—");
  }

  function renderLicense(payload) {
    const lic = payload.license || null;
    const user = payload.user || {};
    if (!lic) return;

    const inst = lic.installation || null;
    const paidNeeded = $("license-paid-needed");
    const installBox = $("license-install-box");
    const codeBox = $("license-code-box");
    const getCodeBtn = $("get-code-btn");
    const unbindBtn = $("unbind-btn");

    paidNeeded.classList.toggle("hidden", user.active);

    if (inst) {
      installBox.classList.remove("hidden");
      installBox.className = "notice ok";
      installBox.innerHTML = `
        <div style="font-weight:600; margin-bottom:8px;">Установка привязана к аккаунту</div>
        <dl class="install-meta">
          <dt>Устройство</dt><dd>${esc(inst.device_name || "—")}</dd>
          <dt>Installation ID</dt><dd title="${esc(inst.installation_id)}">${esc(shortId(inst.installation_id))}</dd>
          <dt>Активирована</dt><dd>${esc(fmtDate(inst.activated_at))}</dd>
          <dt>Последняя проверка</dt><dd>${esc(fmtDate(inst.last_seen_at))}</dd>
        </dl>
        <div class="tiny muted" style="margin-top:8px;">
          ${user.active
            ? "Локальная версия периодически проверяет лицензию онлайн и получает актуальный срок оплаты."
            : "Оплата истекла: локальная версия перестанет запускать новые пары и новые входы. После оплаты доступ обновится автоматически при следующей проверке."}
        </div>`;
      unbindBtn.classList.remove("hidden");
      getCodeBtn.classList.add("hidden");
      codeBox.classList.add("hidden");
    } else {
      installBox.classList.add("hidden");
      unbindBtn.classList.add("hidden");
      getCodeBtn.classList.remove("hidden");
      codeBox.classList.toggle("hidden", !generatedCode);
    }

    getCodeBtn.disabled = !user.active || !!inst;
    getCodeBtn.title = !user.active
      ? "Сначала оплатите доступ"
      : inst ? "Сначала отвяжите текущую установку" : "";

  }

  function renderHistory(invoices) {
    const tbody = $("history-body");
    const table = $("history-table");
    const empty = $("history-empty");
    if (!invoices.length) {
      tbody.innerHTML = "";
      table.classList.add("hidden");
      empty.classList.remove("hidden");
      return;
    }
    empty.classList.add("hidden");
    table.classList.remove("hidden");
    tbody.innerHTML = invoices.map((inv) => {
      const st = inv.status || "pending";
      const pillClass = st === "paid" ? "active" : st === "pending" ? "pending" : "neutral";
      const label = STATUS_LABELS[st] || st;
      return `<tr>
        <td class="nowrap">${esc(fmtDate(inv.created_at))}</td>
        <td class="mono">${esc(inv.days)}</td>
        <td class="mono nowrap">${esc(inv.amount)} USDT</td>
        <td><span class="pill ${pillClass}">${esc(label)}</span></td>
        <td class="tx-short" title="${esc(inv.tx_hash || "")}">${esc(shortTx(inv.tx_hash))}</td>
      </tr>`;
    }).join("");
  }

  function formatRemaining(expiresAt) {
    const exp = new Date(expiresAt).getTime();
    if (Number.isNaN(exp)) return "00:00";
    const sec = Math.max(0, Math.floor((exp - Date.now()) / 1000));
    const h = Math.floor(sec / 3600);
    const m = Math.floor((sec % 3600) / 60);
    const s = sec % 60;
    const pad = (n) => String(n).padStart(2, "0");
    return h > 0 ? `${pad(h)}:${pad(m)}:${pad(s)}` : `${pad(m)}:${pad(s)}`;
  }

  function renderInvoice(inv) {
    const panel = $("invoice-panel");
    panel.classList.remove("hidden");
    activeInvoiceId = inv.id;
    $("inv-amount").innerHTML = `${esc(inv.amount)}<small>USDT</small>`;
    $("inv-days").textContent = String(inv.days);
    $("inv-network").textContent = inv.network || "BEP20 (BNB Smart Chain)";
    $("inv-address").textContent = inv.wallet_address || "—";
    $("inv-countdown").textContent = formatRemaining(inv.expires_at);

    const statusEl = $("inv-status");
    const cancelBtn = $("cancel-invoice-btn");
    const newBtn = $("new-invoice-btn");
    const st = inv.status;

    if (st === "pending") {
      statusEl.className = "notice";
      statusEl.textContent = "Ожидаем платёж в сети BEP20. Статус обновится автоматически после подтверждений.";
      cancelBtn.classList.remove("hidden");
      newBtn.classList.add("hidden");
    } else if (st === "paid") {
      statusEl.className = "notice ok";
      statusEl.textContent = `Оплачено. Доступ продлён до ${fmtDate(inv.credited_until || inv.paid_at)}.`;
      cancelBtn.classList.add("hidden");
      newBtn.classList.remove("hidden");
    } else if (st === "expired") {
      statusEl.className = "notice warn";
      statusEl.textContent = "Время инвойса истекло. Если оплата была отправлена до истечения, она ещё может подтвердиться. Для новой оплаты создайте новый инвойс.";
      cancelBtn.classList.add("hidden");
      newBtn.classList.remove("hidden");
    } else {
      statusEl.className = "notice";
      statusEl.textContent = "Инвойс отменён.";
      cancelBtn.classList.add("hidden");
      newBtn.classList.remove("hidden");
    }
  }

  function startInvoiceTimers(inv) {
    stopTimers();
    const updateCountdown = () => {
      $("inv-countdown").textContent = formatRemaining(inv.expires_at);
    };
    countdownTimer = setInterval(updateCountdown, 1000);
    updateCountdown();

    const expMs = new Date(inv.expires_at).getTime();
    if (inv.status === "paid" || inv.status === "cancelled") {
      return;
    }
    pollTimer = setInterval(async () => {
      try {
        const data = await api(`/invoices/${inv.id}`);
        const fresh = data.invoice;
        const prevStatus = inv.status;
        inv = fresh;
        renderInvoice(fresh);
        if (fresh.status === "paid") {
          stopTimers();
          await refreshMe();
          toast("Оплата получена — сутки добавлены к доступу.", "ok");
        } else if (fresh.status === "expired" && Number.isFinite(expMs) && Date.now() > expMs + 10 * 60 * 1000) {
          stopTimers();
        }
      } catch (e) {
        if (e.status === 401) {
          await showAuth();
        }
      }
    }, 4000);
  }

  function showInvoice(inv) {
    renderInvoice(inv);
    startInvoiceTimers(inv);
  }

  async function refreshMe() {
    const data = await api("/me");
    renderUser(data);
    const invoices = data.invoices || [];
    if (activeInvoiceId) {
      const current = invoices.find((i) => i.id === activeInvoiceId);
      if (current) {
        renderInvoice(current);
        if (current.status === "paid" || current.status === "cancelled") {
          stopTimers();
        }
        return;
      }
    }
    const pending = invoices.find((i) => i.status === "pending");
    if (pending) {
      showInvoice(pending);
    } else {
      $("invoice-panel").classList.add("hidden");
      activeInvoiceId = null;
      stopTimers();
    }
  }

  function showApp(payload) {
    showView("app");
    $("auth-note").classList.add("hidden");
    renderUser(payload);
    const invoices = payload.invoices || [];
    const pending = invoices.find((i) => i.status === "pending");
    if (pending) {
      showInvoice(pending);
    } else {
      $("invoice-panel").classList.add("hidden");
      activeInvoiceId = null;
      stopTimers();
    }
  }

  let tgWidgetInitialized = false;

  function initTelegramWidget() {
    if (tgWidgetInitialized) return;
    if (!config || !config.bot_configured) {
      setAuthNote("Вход через Telegram ещё не настроен: нужен бот и домен ai-chart.duckdns.org в BotFather.");
      return;
    }
    tgWidgetInitialized = true;
    window.onTelegramAuth = async (user) => {
      try {
        const data = await api("/auth/telegram", { method: "POST", body: user });
        showApp(data);
        toast("Вы вошли через Telegram.", "ok");
      } catch (e) {
        setAuthNote(e.message || "Не удалось войти через Telegram");
        toast(e.message || "Ошибка входа", "error");
      }
    };
    const slot = $("tg-login");
    slot.innerHTML = "";
    const script = document.createElement("script");
    script.async = true;
    script.src = "https://telegram.org/js/telegram-widget.js?22";
    script.setAttribute("data-telegram-login", config.bot_username);
    script.setAttribute("data-size", "large");
    script.setAttribute("data-radius", "8");
    script.setAttribute("data-onauth", "onTelegramAuth(user)");
    script.setAttribute("data-request-access", "write");
    slot.appendChild(script);
    setTimeout(() => {
      if (!slot.children.length) {
        setAuthNote("Не удалось загрузить Telegram-виджет. Проверьте блокировщик и обновите страницу.");
      }
    }, 5000);
  }

  async function showAuth() {
    stopTimers();
    activeInvoiceId = null;
    me = null;
    showView("auth");
    setAuthNote("");
    if (!config) {
      try {
        config = await api("/config");
        renderConfig();
      } catch (e) {
        setAuthNote("Сервер временно недоступен. Обновите страницу позже.");
        return;
      }
    }
    if (config.dev_mode) {
      $("dev-login").classList.remove("hidden");
    }
    initTelegramWidget();
  }

  async function createInvoice() {
    if (!config || !config.wallet_configured) {
      toast("Приём USDT ещё не настроен.", "error");
      return;
    }
    const days = parseInt($("days-input").value, 10);
    if (!Number.isFinite(days) || days < 1 || days > (config.max_days || 365)) {
      toast(`Укажите целое число суток от 1 до ${config.max_days || 365}`, "error");
      return;
    }
    const btn = $("create-invoice-btn");
    btn.disabled = true;
    try {
      const data = await api("/invoices", { method: "POST", body: { days } });
      showInvoice(data.invoice);
      await refreshMe();
      toast("Инвойс создан. Отправьте точную сумму USDT BEP20.", "ok");
    } catch (e) {
      if (e.status === 401) {
        await showAuth();
      } else {
        toast(e.message || "Не удалось создать инвойс", "error");
      }
    } finally {
      btn.disabled = !config.wallet_configured;
    }
  }

  async function main() {
    try {
      config = await api("/config");
      renderConfig();
      if (config.dev_mode) {
        $("dev-login").classList.remove("hidden");
      }
    } catch (e) {
      showView("loading");
      $("loading-view").textContent = e.message || "Сервер недоступен";
      return;
    }

    // Кнопки входа/выхода
    $("logout-btn").addEventListener("click", async () => {
      try {
        await api("/auth/logout", { method: "POST", body: {} });
      } catch (e) { /* ignore */ }
      stopTimers();
      await showAuth();
    });

    $("dev-login-btn").addEventListener("click", async () => {
      try {
        const data = await api("/auth/dev", { method: "POST", body: { telegram_id: 1, username: "dev_user" } });
        showApp(data);
        toast("Вход выполнен в DEV-режиме.", "ok");
      } catch (e) {
        setAuthNote(e.message || "DEV-вход недоступен");
      }
    });

    document.querySelectorAll("#day-picker .day-chip").forEach((btn) => {
      btn.addEventListener("click", () => selectDays(btn.dataset.days));
    });
    $("days-input").addEventListener("input", () => {
      const val = parseInt($("days-input").value, 10);
      if (Number.isFinite(val)) {
        selectedDays = val;
        document.querySelectorAll("#day-picker .day-chip").forEach((btn) => {
          btn.classList.toggle("selected", Number(btn.dataset.days) === val);
        });
      }
    });

    $("create-invoice-btn").addEventListener("click", createInvoice);
    $("new-invoice-btn").addEventListener("click", () => {
      $("invoice-panel").classList.add("hidden");
      activeInvoiceId = null;
      stopTimers();
      $("inv-status").textContent = "Ожидаем платёж…";
    });
    $("refresh-btn").addEventListener("click", async () => {
      try {
        await refreshMe();
        toast("Данные обновлены.", "ok");
      } catch (e) {
        if (e.status === 401) await showAuth();
        else toast(e.message || "Не удалось обновить", "error");
      }
    });

    $("copy-address-btn").addEventListener("click", async () => {
      const addr = $("inv-address").textContent || "";
      if (!addr || addr === "—") return;
      try {
        if (navigator.clipboard && navigator.clipboard.writeText) {
          await navigator.clipboard.writeText(addr);
        } else {
          const ta = document.createElement("textarea");
          ta.value = addr;
          ta.style.position = "fixed";
          ta.style.opacity = "0";
          document.body.appendChild(ta);
          ta.select();
          document.execCommand("copy");
          ta.remove();
        }
        toast("Адрес скопирован.", "ok");
      } catch (e) {
        toast("Не удалось скопировать. Выделите адрес вручную.", "error");
      }
    });

    $("get-code-btn").addEventListener("click", async () => {
      const btn = $("get-code-btn");
      btn.disabled = true;
      try {
        const data = await api("/license/code", { method: "POST", body: {} });
        generatedCode = data.code;
        generatedCodeExpires = data.expires_at;
        $("license-code").textContent = data.code;
        $("license-code-expiry").textContent =
          `Действует до ${fmtDate(data.expires_at)}. Код одноразовый — не передавайте его другим.`;
        $("license-code-box").classList.remove("hidden");
        toast("Код активации создан. Введите его в локальном дашборде PRO.", "ok");
        await refreshMe();
      } catch (e) {
        if (e.status === 401) {
          await showAuth();
        } else {
          toast(e.message || "Не удалось получить код активации", "error");
          btn.disabled = false;
        }
      }
    });

    $("copy-code-btn").addEventListener("click", async () => {
      const code = $("license-code").textContent || "";
      if (!code || code === "—") return;
      try {
        if (navigator.clipboard && navigator.clipboard.writeText) {
          await navigator.clipboard.writeText(code);
        } else {
          const ta = document.createElement("textarea");
          ta.value = code;
          ta.style.position = "fixed";
          ta.style.opacity = "0";
          document.body.appendChild(ta);
          ta.select();
          document.execCommand("copy");
          ta.remove();
        }
        toast("Код активации скопирован.", "ok");
      } catch (e) {
        toast("Не удалось скопировать. Выделите код вручную.", "error");
      }
    });


    $("unbind-btn").addEventListener("click", async () => {
      if (!confirm(
        "Отвязать текущую установку? Локальная PRO-версия перестанет запускать новые пары " +
        "и новые входы после следующей проверки лицензии. Управление открытыми позициями останется доступным."
      )) return;
      try {
        await api("/license/unbind", { method: "POST", body: {} });
        generatedCode = null;
        generatedCodeExpires = null;
        $("license-code-box").classList.add("hidden");
        await refreshMe();
        toast("Установка отвязана. Можно получить новый код активации.", "ok");
      } catch (e) {
        if (e.status === 401) {
          await showAuth();
        } else {
          toast(e.message || "Не удалось отвязать установку", "error");
        }
      }
    });

    $("cancel-invoice-btn").addEventListener("click", async () => {
      if (!activeInvoiceId) return;
      try {
        await api(`/invoices/${activeInvoiceId}/cancel`, { method: "POST", body: {} });
        stopTimers();
        $("inv-status").className = "notice";
        $("inv-status").textContent = "Инвойс отменён.";
        $("cancel-invoice-btn").classList.add("hidden");
        $("new-invoice-btn").classList.remove("hidden");
        await refreshMe();
        toast("Инвойс отменён.", "ok");
      } catch (e) {
        toast(e.message || "Не удалось отменить инвойс", "error");
      }
    });

    try {
      const data = await api("/me");
      showApp(data);
    } catch (e) {
      if (e.status === 401) {
        await showAuth();
      } else {
        showView("loading");
        $("loading-view").textContent = e.message || "Ошибка загрузки";
      }
    }
  }

  document.addEventListener("DOMContentLoaded", main);
})();
