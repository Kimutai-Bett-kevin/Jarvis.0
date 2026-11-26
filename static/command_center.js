function setConnection(prefix, configured, yesText = "Configured") {
  const label = document.getElementById(`${prefix}-connection`);
  const dot = document.getElementById(`${prefix}-dot`);
  label.textContent = configured ? yesText : "Not configured";
  label.classList.toggle("is-ready", configured);
  label.classList.toggle("is-missing", !configured);
  dot.classList.toggle("is-ready", configured);
  dot.classList.toggle("is-missing", !configured);
}

async function loadOverview() {
  const runtime = document.getElementById("runtime-status");
  try {
    const response = await fetch("/api/overview", { headers: { Accept: "application/json" } });
    if (response.status === 401) {
      window.location.assign("/login");
      return;
    }
    if (!response.ok) throw new Error(`Status request failed (${response.status})`);

    const data = await response.json();
    runtime.innerHTML = '<i class="online-dot"></i> JARVIS online';

    setConnection("chat", data.chat.configured);
    setConnection("voice", data.voice.configured);
    setConnection("github", data.github.configured);
    setConnection("email", data.email.configured);

    document.getElementById("message-count").textContent = data.conversation.message_count;
    document.getElementById("approval-count").textContent = data.approval.pending ? "1" : "0";
    document.getElementById("approval-detail").textContent = data.approval.pending
      ? `A ${data.approval.kind.replaceAll("_", " ")} action is waiting. Open AI Chat to review it.`
      : "No action is waiting for approval.";
    document.getElementById("model-label").textContent =
      `${data.chat.provider} · ${data.chat.model} · credentials configured`;
  } catch (error) {
    runtime.textContent = "Status unavailable";
    document.getElementById("approval-detail").textContent =
      "Could not load session status. Open AI Chat to continue.";
    console.error("Could not load command centre status:", error);
  }
}

async function loadTasks() {
  const list = document.getElementById("task-list");
  if (!list) return;
  try {
    const response = await fetch("/api/tasks", { headers: { Accept: "application/json" } });
    if (response.status === 401) {
      window.location.assign("/login");
      return;
    }
    if (!response.ok) throw new Error(`Task request failed (${response.status})`);
    const data = await response.json();
    list.replaceChildren();
    if (!data.tasks.length) {
      const empty = document.createElement("li");
      empty.className = "task-empty";
      empty.textContent = "No tracked tasks yet. Start with an objective above.";
      list.appendChild(empty);
      return;
    }
    for (const task of data.tasks) {
      const item = document.createElement("li");
      item.className = "task-row";
      const link = document.createElement("a");
      link.href = `/chat?task_id=${encodeURIComponent(task.id)}`;
      link.className = "task-title";
      link.textContent = task.objective;
      const state = document.createElement("span");
      state.className = `task-state task-state-${task.status}`;
      state.textContent = ({
        active: "open",
        waiting_for_user: "needs your review",
        completed: "completed",
        cancelled: "cancelled",
        failed: "needs attention",
      })[task.status] || task.status.replaceAll("_", " ");
      item.append(link, state);
      if (task.project) {
        const project = document.createElement("span");
        project.className = "task-project";
        project.textContent = task.project.name;
        item.appendChild(project);
      }
      if (task.step_count) {
        const plan = document.createElement("span");
        plan.className = "task-project";
        plan.textContent = `${task.step_count} plan step${task.step_count === 1 ? "" : "s"} · ${task.ready_steps} ready`;
        item.appendChild(plan);
      }
      if (task.branch_name) {
        const branch = document.createElement("span");
        branch.className = "task-project";
        branch.textContent = `branch ${task.branch_name}`;
        item.appendChild(branch);
      }
      list.appendChild(item);
    }
  } catch (error) {
    const failed = document.createElement("li");
    failed.className = "task-empty";
    failed.textContent = "Task history could not be loaded.";
    list.replaceChildren(failed);
    console.error("Could not load tasks:", error);
  }
}

async function loadProjects() {
  const select = document.getElementById("command-project");
  const title = document.getElementById("project-summary-title");
  const copy = document.getElementById("project-summary-copy");
  if (!select) return;
  try {
    const response = await fetch("/api/projects", { headers: { Accept: "application/json" } });
    if (response.status === 401) {
      window.location.assign("/login");
      return;
    }
    if (!response.ok) throw new Error(`Project request failed (${response.status})`);
    const data = await response.json();
    select.replaceChildren(new Option("No project selected", ""));
    for (const project of data.projects) {
      select.add(new Option(`${project.name} · ${project.profile.languages.join(", ") || "project"}`, project.id));
    }
    if (data.projects.length) {
      title.textContent = `${data.projects.length} authorized project${data.projects.length === 1 ? "" : "s"}`;
      copy.textContent = data.projects.map(project => `${project.name} (${project.root_path})`).join(" · ");
    }
  } catch (error) {
    title.textContent = "Project access unavailable";
    copy.textContent = "Could not load authorized project folders.";
    console.error("Could not load projects:", error);
  }
}

async function loadDevices() {
  const list = document.getElementById("device-list");
  if (!list) return;
  try {
    const response = await fetch("/api/devices", { headers: { Accept: "application/json" } });
    if (response.status === 401) return window.location.assign("/login");
    if (!response.ok) throw new Error(`Device request failed (${response.status})`);
    const data = await response.json();
    list.replaceChildren();
    if (!data.devices.length) {
      const empty = document.createElement("li");
      empty.className = "task-empty";
      empty.textContent = "No devices paired yet.";
      list.appendChild(empty);
      return;
    }
    for (const device of data.devices) {
      const row = document.createElement("li");
      row.className = "device-row";
      const details = document.createElement("div");
      const name = document.createElement("strong");
      name.textContent = device.name;
      const meta = document.createElement("span");
      meta.textContent = `${device.platform} · ${device.status === "paired" ? (device.connected ? "connected" : "offline") : device.status}`;
      details.append(name, meta);
      row.appendChild(details);
      if (device.status === "pending") {
        const confirm = document.createElement("button");
        confirm.type = "button";
        confirm.className = "device-action";
        confirm.dataset.deviceAction = "confirm";
        confirm.dataset.deviceId = device.id;
        confirm.textContent = "Confirm pairing";
        row.appendChild(confirm);
      } else if (device.status === "paired") {
        const revoke = document.createElement("button");
        revoke.type = "button";
        revoke.className = "device-action device-revoke";
        revoke.dataset.deviceAction = "revoke";
        revoke.dataset.deviceId = device.id;
        revoke.textContent = "Revoke";
        row.appendChild(revoke);
      }
      list.appendChild(row);
    }
  } catch (error) {
    list.replaceChildren();
    const failed = document.createElement("li");
    failed.className = "task-empty";
    failed.textContent = "Device list could not be loaded.";
    list.appendChild(failed);
    console.error("Could not load devices:", error);
  }
}

async function deviceRequest(path, options = {}) {
  const error = document.getElementById("device-error");
  error.hidden = true;
  try {
    const response = await fetch(path, { ...options, headers: { Accept: "application/json", ...(options.headers || {}) } });
    const payload = await response.json();
    if (!response.ok) throw new Error(payload.detail || "Device request failed.");
    return payload;
  } catch (reason) {
    error.textContent = reason.message || "Device request failed.";
    error.hidden = false;
    return null;
  }
}

document.getElementById("create-pairing")?.addEventListener("click", async () => {
  const result = await deviceRequest("/api/devices/pairing", { method: "POST" });
  if (!result) return;
  const panel = document.getElementById("pairing-instructions");
  panel.replaceChildren();
  const heading = document.createElement("strong");
  heading.textContent = `Enter this one-time code on the device within 5 minutes: ${result.code}`;
  const command = document.createElement("code");
  command.textContent = `python local_agent.py pair --server ${window.location.origin} --code ${result.code}`;
  const note = document.createElement("span");
  note.textContent = "After the agent submits its public key, confirm that device here. The code is shown only once.";
  panel.append(heading, command, note);
  panel.hidden = false;
});

document.getElementById("device-list")?.addEventListener("click", async (event) => {
  const button = event.target.closest("button[data-device-action]");
  if (!button) return;
  const action = button.dataset.deviceAction;
  const result = await deviceRequest(`/api/devices/${encodeURIComponent(button.dataset.deviceId)}/${action}`, { method: "POST" });
  if (result) await loadDevices();
});

loadOverview();
loadTasks();
loadProjects();
loadDevices();
