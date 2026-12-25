window.MoldUI = {
  async api(url, opts = {}) {
    const cfg = { credentials: "same-origin", ...opts };
    if (cfg.body && !(cfg.body instanceof FormData) && typeof cfg.body === "object") {
      cfg.headers = { "Content-Type": "application/json", ...(cfg.headers || {}) };
      cfg.body = JSON.stringify(cfg.body);
    }
    const res = await fetch(url, cfg);
    let data = null;
    try { data = await res.json(); } catch (_) { data = {}; }
    if (!res.ok) {
      const msg = (data && (data.detail || data.message)) || `请求失败 (${res.status})`;
      throw new Error(msg);
    }
    return data;
  },

  toast(msg, type = "ok") {
    let el = document.getElementById("global-toast");
    if (!el) {
      el = document.createElement("div");
      el.id = "global-toast";
      el.className = "toast";
      document.body.appendChild(el);
    }
    el.textContent = msg;
    el.className = `toast show ${type}`;
    clearTimeout(window.__toastTimer);
    window.__toastTimer = setTimeout(() => { el.classList.remove("show"); }, 4200);
  },

  esc(str) {
    return String(str ?? "").replace(/[&<>"']/g, m => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[m]));
  },

  alertBadge(level) {
    const map = {
      NORMAL: ["b-green", "绿灯正常"],
      YELLOW: ["b-yellow", "黄灯筹备"],
      ORANGE: ["b-orange", "橙灯排程"],
      RED: ["b-red", "红灯超限"],
    };
    const [cls, txt] = map[level] || ["b-navy", level];
    return `<span class="badge ${cls}">${txt}</span>`;
  },

  procLabel(p) {
    return { INJECTION: "注塑", STAMPING: "冲压", ASSEMBLY: "组立", PACKAGING: "包装", DIECASTING: "压铸" }[p] || p;
  },

  lockBadges(m) {
    const parts = [];
    if (m.quality_frozen) parts.push(`<span class="badge b-red">QE质量冻结</span>`);
    if (m.life_expired_locked) parts.push(`<span class="badge b-red">总寿命锁</span>`);
    if (m.overdue_locked) {
      if (m.active_waiver) parts.push(`<span class="badge b-orange">特批运行(余${m.active_waiver.remaining_shots}次)</span>`);
      else parts.push(`<span class="badge b-red">超模次强锁</span>`);
    }
    return parts.length ? parts.join(" ") : `<span class="badge b-green">正常</span>`;
  },

  renderBarChart(containerId, items, labelKey, valKey, color = "#1d63b8") {
    const el = document.getElementById(containerId);
    if (!el) return;
    if (!items || !items.length) {
      el.innerHTML = `<div style="color:#64748b;padding:12px;">暂无统计数据</div>`;
      return;
    }
    const maxV = Math.max(...items.map(i => Number(i[valKey] || 0)), 1);
    el.innerHTML = items.map(i => {
      const pct = Math.round((Number(i[valKey] || 0) / maxV) * 100);
      return `<div style="margin-bottom:9px;">
        <div style="display:flex;justify-content:space-between;font-size:12.5px;margin-bottom:3px;">
          <span style="font-weight:600;color:#0b2038;">${this.esc(i[labelKey])}</span>
          <span style="font-weight:700;color:${color};">${this.esc(i[valKey])}</span>
        </div>
        <div style="height:8px;background:#eaf0f7;border-radius:99px;overflow:hidden;">
          <div style="width:${pct}%;height:100%;background:${color};border-radius:99px;"></div>
        </div>
      </div>`;
    }).join("");
  }
};
