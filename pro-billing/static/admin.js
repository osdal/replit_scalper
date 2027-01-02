(() => {
  "use strict";

  const API_BASE = location.pathname.startsWith("/pro") ? "/pro-api" : "";
  const $ = (id) => document.getElementById(id);
  let adminToken = sessionStorage.getItem("pro_admin_token") || "";
  let toastTimer = null;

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
    return tx.length > 18 ? `${tx.slice(0, 10)}…${tx.slice(-6)}` : tx;
  }

  function toast(message, kind = "") {
    const el = $("toast");
    el.textContent = message;
    el.className = `toast ${kind}`.trim();
    el.classList.remove("hidden");
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => el.classList.add("hidden"), 4500);
  }

  function setNote(text) {
    const el = $("admin-note");
    if (!text) {
      el.classList.add("hidden");
      return;
    }
    el.textContent = text;
    el.classList.remove("hidden");
  }

  async function api(path, options = {}) {
    const opts = { ...options };
    opts.headers = {
      ...(options.headers || {}),
      "X-Admin-Token": adminToken,
    };
    if (opts.body && typeof opts.body !== "string") {
      opts.body = JSON.stringify(opts.body);
      opts.headers["Content-Type"] = "application/json";
    }
    const res = await fetch(API_BASE + path, opts);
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

  function renderOverview(data) {
    $("admin-login").classList.add("hidden");
    $("admin-app").classList.remove("hidden");
    if (!data.wallet_configured) {
      setNote("BEP20-кошелёк не настроен: инвойсы через /pro сейчас не создаются.");
    } else if (!data.usdt_contract) {
      setNote("Не указан контракт USDT.");
    } else {
      setNote("");
    }

    const activeUsers = data.users.filter((u) => u.active).length;
    const pendingInvoices = data.invoices.filter((i) => i.status === "pending").length;
    const pendingBanners = data.pending_banners ?? (data.banners || []).filter((b) => b.status === "pending").length;
    $("stats-row").innerHTML = [
      ["Пользователей", data.users.length],
      ["Активных", activeUsers],
      ["Инвойсов", data.invoices.length],
      ["Ожидают", pendingInvoices],
      ["Баннеров на проверке", pendingBanners],
      ["Кошелёк", data.wallet_configured ? "настроен" : "не настроен"],
    ].map(([label, value]) => `<span class="stat-chip">${esc(label)}<b>${esc(value)}</b></span>`).join("");

    renderBanners(data.banners || []);

    $("users-body").innerHTML = data.users.map((u) => {
      const name = [u.first_name, u.last_name].filter(Boolean).join(" ");
      const handle = u.username ? `@${u.username}` : "";
      return `<tr>
        <td class="mono">${esc(u.id)}</td>
        <td class="mono">${esc(u.telegram_id)} <span class="muted">${esc(handle)}</span></td>
        <td>${esc(name)}</td>
        <td class="mono">${esc(fmtDate(u.paid_until))}</td>
        <td>${u.active ? '<span class="pill active">ACTIVE</span>' : '<span class="pill neutral">NO</span>'}</td>
        <td class="mono">${esc(u.days_left)}</td>
      </tr>`;
    }).join("") || '<tr><td colspan="6" class="muted">Пользователей пока нет.</td></tr>';

    $("invoices-body").innerHTML = data.invoices.map((inv) => {
      const pillClass = inv.status === "paid" ? "active" : inv.status === "pending" ? "pending" : "neutral";
      const label = { pending: "Ожидает", paid: "Оплачено", expired: "Истёк", cancelled: "Отменён" }[inv.status] || inv.status;
      return `<tr>
        <td class="mono">${esc(inv.id)}</td>
        <td class="mono">${esc(inv.user_id)}</td>
        <td class="nowrap">${esc(fmtDate(inv.created_at))}</td>
        <td class="mono">${esc(inv.days)}</td>
        <td class="mono nowrap">${esc(inv.amount)} USDT</td>
        <td><span class="pill ${pillClass}">${esc(label)}</span></td>
        <td class="nowrap">${esc(fmtDate(inv.expires_at))}</td>
        <td class="tx-short" title="${esc(inv.tx_hash || "")}">${esc(shortTx(inv.tx_hash))}</td>
      </tr>`;
    }).join("") || '<tr><td colspan="8" class="muted">Инвойсов пока нет.</td></tr>';

    const unmatched = data.unmatched_transfers || [];
    $("unmatched-empty").classList.toggle("hidden", unmatched.length > 0);
    $("unmatched-table").classList.toggle("hidden", unmatched.length === 0);
    $("unmatched-body").innerHTML = unmatched.map((tr) => `<tr>
      <td class="mono">${esc(tr.id)}</td>
      <td class="tx-short" title="${esc(tr.tx_hash)}">${esc(shortTx(tr.tx_hash))}</td>
      <td class="mono nowrap">${esc(tr.amount_display)} USDT</td>
      <td class="mono">${esc(tr.block_number)}</td>
      <td><span class="pill neutral">${esc(tr.status)}</span></td>
      <td class="nowrap">${esc(fmtDate(tr.created_at))}</td>
    </tr>`).join("");
  }

  const adminImageUrls = [];

  function clearAdminImages() {
    while (adminImageUrls.length) {
      URL.revokeObjectURL(adminImageUrls.pop());
    }
  }

  function bannerStatusPill(status) {
    if (status === "pending") return '<span class="pill pending">НА ПРОВЕРКЕ</span>';
    if (status === "rejected") return '<span class="pill inactive">ОТКЛОНЁН</span>';
    return '<span class="pill active">ОДОБРЕН</span>';
  }

  async function loadAdminBannerImages() {
    const imgs = Array.from(document.querySelectorAll("#banners-list img[data-banner-file]"));
    await Promise.all(imgs.map(async (img) => {
      const id = img.getAttribute("data-banner-id");
      const file = img.getAttribute("data-banner-file");
      try {
        const res = await fetch(
          `${API_BASE}/admin/banners/${encodeURIComponent(id)}/file/${encodeURIComponent(file)}`,
          { headers: { "X-Admin-Token": adminToken } },
        );
        if (!res.ok) return;
        const blob = await res.blob();
        const url = URL.createObjectURL(blob);
        adminImageUrls.push(url);
        img.src = url;
      } catch (e) {
        /* изображение не загрузилось — карточка остаётся без превью */
      }
    }));
  }

  function renderBanners(banners) {
    clearAdminImages();
    const box = $("banners-list");
    if (!box) return;
    if (!banners.length) {
      box.innerHTML = '<div class="muted small">Баннеров нет.</div>';
      return;
    }
    box.innerHTML = banners.map((b) => {
      const owner = b.owner || {};
      const name = [owner.first_name, owner.last_name].filter(Boolean).join(" ");
      const handle = owner.username ? `@${owner.username}` : "";
      const images = [];
      if (b.pc && b.pc.file) {
        images.push(`<figure><img class="banner-thumb" data-banner-id="${esc(b.id)}" data-banner-file="${esc(b.pc.file)}" alt="ПК"><figcaption>ПК · версия ${esc(b.version)}</figcaption></figure>`);
      }
      if (b.mobile && b.mobile.file) {
        images.push(`<figure><img class="banner-thumb banner-thumb-mobile" data-banner-id="${esc(b.id)}" data-banner-file="${esc(b.mobile.file)}" alt="Телефон"><figcaption>Телефон</figcaption></figure>`);
      }
      const old = b.approved
        ? `<div class="small muted">Пока идёт проверка, на сайте показывается прежняя версия: <a href="${esc(b.approved.link_url)}" target="_blank" rel="noreferrer">${esc(b.approved.link_url)}</a></div>`
        : "";
      const reason = b.rejection_reason
        ? `<div class="small" style="color:#ffb4ae;">Причина отклонения: ${esc(b.rejection_reason)}</div>`
        : "";
      const actions = [];
      if (b.status === "pending" || b.status === "rejected") {
        actions.push(`<button class="btn btn-primary btn-sm" data-banner-action="approve" data-banner-id="${esc(b.id)}" type="button">Одобрить</button>`);
      }
      if (b.status === "pending") {
        actions.push(`<button class="btn btn-sm" data-banner-action="reject" data-banner-id="${esc(b.id)}" type="button">Отклонить</button>`);
      }
      actions.push(`<button class="btn btn-danger btn-sm" data-banner-action="delete" data-banner-id="${esc(b.id)}" type="button">Удалить</button>`);
      if (b.status !== "approved") {
        actions.push(`<button class="btn btn-ghost btn-sm" data-banner-action="delete-mistake" data-banner-id="${esc(b.id)}" type="button">Удалить по ошибке (+дни)</button>`);
      }
      return `<div class="banner-admin-item">
        <div class="banner-admin-head">
          <div><b>#${esc(b.id)}</b> ${bannerStatusPill(b.status)} <span class="small muted">${esc(fmtDate(b.last_change_at || b.updated_at))}</span></div>
          <div class="small muted">user #${esc(owner.id || b.user_id)} · tg ${esc(owner.telegram_id || "—")} ${esc(handle)} ${esc(name)} · Pro до ${esc(fmtDate(owner.paid_until))}${owner.active ? "" : " (не активна)"}</div>
        </div>
        <div class="small">Ссылка: <a href="${esc(b.link_url)}" target="_blank" rel="noreferrer">${esc(b.link_url)}</a></div>
        ${reason}
        ${old}
        <div class="banner-admin-thumbs">${images.join("")}</div>
        <div class="banner-admin-actions">${actions.join("")}</div>
      </div>`;
    }).join("");
    void loadAdminBannerImages();
  }

  async function load() {
    if (!adminToken) {
      $("admin-login").classList.remove("hidden");
      $("admin-app").classList.add("hidden");
      return;
    }
    try {
      const data = await api("/admin/overview");
      renderOverview(data);
    } catch (e) {
      if (e.status === 401 || e.status === 503) {
        sessionStorage.removeItem("pro_admin_token");
        adminToken = "";
        $("admin-app").classList.add("hidden");
        $("admin-login").classList.remove("hidden");
        const err = $("admin-login-error");
        err.textContent = e.message || "Неверный токен";
        err.classList.remove("hidden");
      } else {
        toast(e.message || "Ошибка загрузки", "error");
      }
    }
  }

  async function main() {
    if (adminToken) {
      $("admin-token-input").value = adminToken;
    }
    $("admin-login-btn").addEventListener("click", async () => {
      adminToken = $("admin-token-input").value.trim();
      $("admin-login-error").classList.add("hidden");
      if (!adminToken) {
        $("admin-login-error").textContent = "Введите токен";
        $("admin-login-error").classList.remove("hidden");
        return;
      }
      sessionStorage.setItem("pro_admin_token", adminToken);
      await load();
      if (adminToken) {
        const err = $("admin-login-error");
        if (!$("admin-app").classList.contains("hidden")) {
          toast("Вход выполнен.", "ok");
        } else if (!err.textContent) {
          err.textContent = "Не удалось войти";
          err.classList.remove("hidden");
        }
      }
    });
    $("admin-refresh-btn").addEventListener("click", async () => {
      await load();
      toast("Обновлено.", "ok");
    });
    $("admin-logout-btn").addEventListener("click", () => {
      sessionStorage.removeItem("pro_admin_token");
      adminToken = "";
      $("admin-token-input").value = "";
      $("admin-app").classList.add("hidden");
      $("admin-login").classList.remove("hidden");
    });
    $("grant-btn").addEventListener("click", async () => {
      const userId = parseInt($("grant-user-id").value, 10);
      const days = parseInt($("grant-days").value, 10);
      const note = $("grant-note").value.trim();
      if (!Number.isFinite(userId) || userId < 1 || !Number.isFinite(days) || days < 1) {
        toast("Укажите корректные ID пользователя и число суток.", "error");
        return;
      }
      try {
        const res = await api(`/admin/users/${userId}/grant`, {
          method: "POST",
          body: { days, note },
        });
        toast(`Начислено ${days} сут. до ${fmtDate(res.user.paid_until)}`, "ok");
        $("grant-note").value = "";
        await load();
      } catch (e) {
        toast(e.message || "Не удалось начислить", "error");
      }
    });
    $("banners-list").addEventListener("click", async (ev) => {
      const btn = ev.target.closest("button[data-banner-action]");
      if (!btn) return;
      const id = parseInt(btn.getAttribute("data-banner-id"), 10);
      const action = btn.getAttribute("data-banner-action");
      if (!Number.isFinite(id) || id < 1) return;
      try {
        if (action === "approve") {
          await api(`/admin/banners/${id}/approve`, { method: "POST", body: {} });
          toast(`Баннер #${id} одобрен и опубликован.`, "ok");
        } else if (action === "reject") {
          const reason = window.prompt(`Причина отклонения баннера #${id}:`, "");
          if (reason === null) return;
          if (!reason.trim()) {
            toast("Укажите причину отклонения.", "error");
            return;
          }
          await api(`/admin/banners/${id}/reject`, {
            method: "POST",
            body: { reason: reason.trim() },
          });
          toast(`Баннер #${id} отклонён.`, "ok");
        } else if (action === "delete") {
          if (!window.confirm(`Удалить баннер #${id} как нарушение? Деньги за Pro не возвращаются.`)) return;
          await api(`/admin/banners/${id}/delete`, {
            method: "POST",
            body: { reason: "violation" },
          });
          toast(`Баннер #${id} удалён.`, "ok");
        } else if (action === "delete-mistake") {
          const raw = window.prompt(`Удалить баннер #${id} по ошибке и продлить срок Pro на сколько дней?`, "1");
          if (raw === null) return;
          const days = parseInt(raw, 10);
          if (!Number.isFinite(days) || days < 1 || days > 3650) {
            toast("Укажите число дней от 1 до 3650.", "error");
            return;
          }
          await api(`/admin/banners/${id}/delete`, {
            method: "POST",
            body: { reason: "mistake", compensate_days: days },
          });
          toast(`Баннер #${id} удалён, срок Pro продлён на ${days} сут.`, "ok");
        }
        await load();
      } catch (e) {
        toast(e.message || "Не удалось выполнить действие", "error");
      }
    });

    $("confirm-btn").addEventListener("click", async () => {
      const invoiceId = parseInt($("confirm-invoice-id").value, 10);
      const tx = $("confirm-tx").value.trim();
      if (!Number.isFinite(invoiceId) || invoiceId < 1) {
        toast("Укажите ID инвойса.", "error");
        return;
      }
      try {
        const res = await api(`/admin/invoices/${invoiceId}/confirm`, {
          method: "POST",
          body: { tx_hash: tx || null, note: "manual admin confirm" },
        });
        toast(`Инвойс #${invoiceId} подтверждён: +${res.days} сут.`, "ok");
        $("confirm-invoice-id").value = "";
        $("confirm-tx").value = "";
        await load();
      } catch (e) {
        toast(e.message || "Не удалось подтвердить", "error");
      }
    });

    await load();
  }

  document.addEventListener("DOMContentLoaded", main);
})();
