(() => {
  // Staff banner: works without the admin panel and without authentication.
  const warning = document.getElementById("drWarning");
  async function banner() {
    if (!warning) return;
    try {
      const response = await fetch("/api/recovery-status", {cache:"no-store"});
      const data = await response.json();
      if (!data.enabled || data.mode === "NORMAL") { warning.hidden = true; return; }
      const age = data.inventory_age_seconds == null ? "unknown" : Math.round(data.inventory_age_seconds) + " s";
      warning.textContent = data.mode + ": " + data.reason +
        " Inventory source: " + data.inventory_source + " (age " + age + "). " +
        (data.automatic ? "Automatic allotments continue." : "Automatic allotments are paused.");
      warning.hidden = false;
    } catch (error) {
      warning.hidden = true;
    }
  }
  banner();
  setInterval(banner, 60000);

  const panel = document.getElementById("drPanel");
  if (!panel) return;
  const url = "/api/disaster-recovery";
  const output = document.getElementById("drStatus");
  let generation;

  async function refresh(options) {
    try {
      const response = await fetch(url, options);
      if (!response.ok) throw new Error((await response.json()).error || "Recovery status unavailable");
      const data = await response.json();
      const state = data.control;
      generation = state.generation;
      output.textContent = [
        state.mode + " · " + state.reason,
        "Render and Supabase reachable · Generation " + generation,
        "Last verified inventory  " + (state.verified_at || "Unknown") + (state.fresh ? " (fresh)" : " (expired)"),
        "Last confirmed synchronization  " + (state.last_sync || "Unknown"),
        "Google Sheets failures  " + state.failures + (state.blocked ? " (credentials require attention)" : ""),
        "Automatic allotments  " + (data.automatic ? "Allowed" : "Paused"),
        "Manual Sheets  " + (data.manual ? "Fenced; verify activation in DR Control" : "Closed"),
        "Outgoing synchronization  " + (data.outgoing ? "Allowed" : state.checkpoint),
        "Outbox  " + JSON.stringify(data.outbox),
        ...data.history.map(row => row.join(" · "))
      ].join("\n");
      const conflicts = document.getElementById("drConflicts");
      conflicts.replaceChildren();
      for (const [id, kind] of data.conflicts) {
        const button = document.createElement("button");
        button.textContent = "Inspect " + kind + " · generation " + id;
        button.onclick = async () => {
          const response = await fetch(url + "?" + new URLSearchParams({generation:id, conflict:kind}));
          output.textContent = JSON.stringify(await response.json(), null, 2);
        };
        conflicts.appendChild(button);
        if (kind === "allocations" && id === generation && state.checkpoint === "conflict") {
          for (const prefer of ["database", "worksheet"]) {
            const resolve = document.createElement("button");
            resolve.textContent = "Use " + prefer + " assignments for disputed groups";
            resolve.onclick = async () => {
              if (!window.confirm(resolve.textContent + "? Compatible assignments from both sources will be retained.")) return;
              const response = await fetch(url+"/resolve",{method:"POST",headers:{"Content-Type":"application/json"},
                body:JSON.stringify({generation,prefer,confirm:true})});
              if (response.ok) refresh();
              else output.textContent = (await response.json()).error;
            };
            conflicts.appendChild(resolve);
          }
        }
      }
    } catch (error) {
      output.textContent = error.message;
    }
  }
  panel.addEventListener("toggle", () => { if (panel.open) refresh(); });
  for (const button of panel.querySelectorAll("[data-dr]")) {
    button.onclick = () => {
      if (window.confirm(button.textContent + " for authority generation " + generation + "?")) {
        refresh({method:"POST",headers:{"Content-Type":"application/json"},
                 body:JSON.stringify({action:button.dataset.dr, generation, confirm:true})});
      }
    };
  }
})();

