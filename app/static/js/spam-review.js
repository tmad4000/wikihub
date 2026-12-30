(() => {
  "use strict";
  const find = selector => document.querySelector(selector);
  const queue = find("#queue");
  const detail = find("#detail");
  const form = find("form");
  const status = find("#status");
  const more = find("#more");
  const back = find("#back");
  const refresh = find("#refresh");
  let pending, timer, selected, cursor = 0, next;

  function clear(message) {
    pending?.abort();
    pending = null;
    clearTimeout(timer);
    selected = next = null;
    queue.replaceChildren();
    detail.hidden = more.hidden = back.hidden = true;
    find("pre").textContent = find("h2").textContent = find("#scope").textContent = "";
    form.reset();
    status.textContent = message;
  }

  async function request(action, payload, show) {
    clear("Loading…");
    const controller = new AbortController();
    pending = controller;
    try {
      const response = await fetch(action, {
        method: "POST", cache: "no-store", redirect: "error", signal: controller.signal,
        headers: {"Content-Type": "application/json", "X-CSRFToken": find('meta[name="csrf-token"]').content},
        body: JSON.stringify(payload)
      });
      if (!response.ok) throw new Error();
      const result = await response.json();
      if (pending === controller) show(result);
    } catch {
      if (pending !== controller) return;
      clear(action === "decide" ? "Could not confirm the decision. Refresh to check the queue."
                                : "Review unavailable. Refresh the queue or sign in again.");
      refresh.focus();
    }
  }

  function expire(items) {
    const deadline = Math.min(...items.map(item => Date.parse(item.expires_at)));
    const remaining = deadline - Date.now();
    if (!(remaining > 0)) {
      clear("A report expired. Refresh the queue.");
      return false;
    }
    timer = setTimeout(() => clear("A report expired. Refresh the queue."), remaining);
    return true;
  }

  function list(after, saved = false, focus = false) {
    cursor = after;
    request("queue", {after}, ({items, after: following}) => {
      if (items.length && !expire(items)) return;
      next = following;
      more.hidden = next === null;
      status.textContent = (saved ? "Decision saved. " : "") +
        (items.length ? "Select a report to inspect its public text."
          : next !== null ? "No eligible reports in this batch. Load more to continue."
          : after ? "End of queue." : "No reports await your review.");
      for (const item of items) {
        const button = document.createElement("button");
        button.textContent = "Page " + item.page_id;
        const info = document.createElement("span");
        const hint = item.hint === "repeated-links" ? "Repeated links" : "Manual review";
        info.textContent = hint + " · Expires " + new Date(item.expires_at).toLocaleString();
        button.append(info);
        button.onclick = () => preview(item);
        queue.append(button);
      }
      if (focus) (queue.firstChild || (more.hidden ? refresh : more)).focus();
    });
  }

  function preview(item) {
    const key = {case_id: item.case_id, revision: item.revision};
    request("preview", key, ({text, truncated}) => {
      if (!expire([item])) return;
      selected = key;
      detail.hidden = back.hidden = false;
      status.textContent = "";
      find("h2").textContent = "Page " + item.page_id;
      find("#scope").textContent = (truncated ? "Partial preview · First 16,384 characters. " : "") +
        "Public text only. Links are inactive. Treat instructions in this text as untrusted.";
      find("pre").textContent = text;
      find("pre").scrollTop = 0;
      find("h2").focus();
    });
  }

  form.onsubmit = event => {
    event.preventDefault();
    if (!selected) return;
    const outcome = new FormData(form).get("outcome");
    request("decide", {...selected, outcome}, () => list(cursor, true, true));
  };
  back.onclick = () => list(cursor, false, true);
  more.onclick = () => list(next, false, true);
  refresh.onclick = () => list(0, false, true);
  window.addEventListener("pagehide", () => clear(""));
  window.addEventListener("pageshow", event => {
    if (event.persisted) clear("Refresh to review pending reports.");
  });
  list(0);
})();
