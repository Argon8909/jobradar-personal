"use strict";
const byId = id => document.getElementById(id);
const form = byId("chat-form"), input = byId("message"), send = byId("send");
const conversation = byId("conversation"), messages = byId("messages");
const searchDialog = byId("search-panel"), searchResults = byId("search-results");
const openResults = byId("open-search-results"), searchStatus = byId("search-progress-label");
let csrf = null, busy = false, nextBefore = null, loadingOlder = false;
let selectingText = false, deferredHistory = null;

function isReadingSelection() {
  const selection = window.getSelection();
  if (selectingText) return true;
  if (!selection || selection.isCollapsed || !selection.rangeCount) return false;
  const range = selection.getRangeAt(0);
  return range.intersectsNode(conversation) || range.intersectsNode(searchResults);
}

for (const area of [conversation, searchResults]) {
  area.addEventListener("pointerdown", event => {
    selectingText = !event.target.closest("button, a");
  });
}
function resumeRendering() {
  if (isReadingSelection()) return;
  if (deferredHistory) {
    updateHistory(deferredHistory, false);
    deferredHistory = null;
  }
  renderSearchResults();
}
for (const event of ["pointerup", "pointercancel"]) {
  window.addEventListener(event, () => {
    selectingText = false;
    requestAnimationFrame(resumeRendering);
  });
}
document.addEventListener("selectionchange", resumeRendering);

async function api(url, options = {}) {
  const response = await fetch(url, {credentials: "same-origin", ...options});
  let body;
  try { body = await response.json(); } catch (_) { throw new Error("Не удалось прочитать ответ приложения."); }
  if (!response.ok) throw new Error(body.error?.message || "Не удалось выполнить запрос.");
  return body;
}
async function sendMessage(text) {
  const response = await fetch("/api/chat", {method:"POST", credentials:"same-origin",
    headers:{"Content-Type":"application/json", "Accept":"application/x-ndjson", "X-JobRadar-CSRF":csrf},
    body:JSON.stringify({message:text})});
  if (!response.ok) {
    const body = await response.json();
    throw new Error(body.error?.message || "Не удалось выполнить запрос.");
  }
  const reader = response.body.getReader(), decoder = new TextDecoder();
  let buffer = "", completed = false;
  function accept(line) {
    if (!line.trim()) return;
    const event = JSON.parse(line), data = event.data;
    if (event.event === "search_started" || event.event === "search_finished") pollSearch();
    if (event.event === "assessment_progress") byId("status").textContent = data.message;
    if (event.event === "source_action_required") byId("status").textContent = "Откройте окно HH.ru и завершите проверку или вход. Поиск ожидает вашего действия.";
    if (event.event === "source_warning") byId("status").textContent = "Поиск продолжается…";
    if (event.event === "source_resumed") byId("status").textContent = "Продолжаем поиск…";
    if (event.event === "answer") {
      completed = true;
      if (data.error) throw new Error(data.answer);
      if (data.control) byId("search-control-status").textContent=data.answer;
    }
  }
  try {
    while (true) {
      const {value, done} = await reader.read();
      buffer += decoder.decode(value || new Uint8Array(), {stream:!done});
      const lines = buffer.split("\n"); buffer = lines.pop();
      for (const line of lines) accept(line);
      if (done) { accept(buffer); break; }
    }
    if (!completed) throw new Error("Соединение закрыто до завершения ответа.");
  } finally { reader.releaseLock(); }
}
let searchTimer = null, pollingSearch = false, latestTask = null, stopFeedbackTaskId = null;
let openedTaskId = null, renderedSummary = null;

function renderSearchResults() {
  if (!searchDialog.open || isReadingSelection()) return;
  if (openedTaskId !== latestTask?.task_id) {
    searchDialog.close();
    return;
  }
  if (renderedSummary !== latestTask.summary) {
    appendTextWithLinks(searchResults, latestTask.summary);
    renderedSummary = latestTask.summary;
  }
}

openResults.addEventListener("click", () => {
  if (!latestTask) return;
  openedTaskId = latestTask.task_id;
  renderedSummary = null;
  byId("search-results-title").textContent = `Результаты поиска #${openedTaskId}`;
  searchDialog.showModal();
  renderSearchResults();
  searchResults.scrollTop = 0;
  pollSearch();
});
searchDialog.addEventListener("close", () => {
  searchResults.replaceChildren();
  selectingText = false;
  resumeRendering();
});

function showSearchStatus(task, active) {
  const id = task?.task_id;
  if (stopFeedbackTaskId !== null && id === stopFeedbackTaskId && !active) {
    byId("search-control-status").textContent = task.status === "cancelled" ? `Поиск #${id} остановлен.` : "";
    stopFeedbackTaskId = null;
  }
  let label = "";
  if (active) {
    label = task.execution?.stop_requested ? `Поиск #${id}: остановка принята.` :
      (task.status === "pending" ? `Поиск #${id} ожидает запуска.` : `Поиск #${id} выполняется.`);
    if (!task.execution?.stop_requested && task.execution?.collector?.notice?.event === "source_action_required") {
      label += " Завершите проверку или вход в окне HH.ru.";
    }
  }
  if (searchStatus.textContent !== label) searchStatus.textContent = label;
  searchStatus.hidden = !label;
}
async function pollSearch() {
  if (pollingSearch) return;
  pollingSearch = true;
  clearTimeout(searchTimer);
  let nextPollMs = 15000;
  try {
    const {task} = await api("/api/search-progress");
    latestTask = task;
    openResults.hidden = !task;
    const active = task && ["pending","running"].includes(task.status);
    nextPollMs = active ? 1000 : 15000;
    byId("stop-search").disabled = !task || !["pending","running"].includes(task.status) || Boolean(task.execution?.stop_requested);
    byId("stop-search").textContent = active && task.execution?.stop_requested ? "Останавливаем…" : "■ Остановить поиск";
    byId("stop-search").title = active ? "Мягкая остановка; полученные результаты сохранятся" : "Поиск не запущен";
    showSearchStatus(task, active);
    renderSearchResults();
  } catch (_) {
    nextPollMs = 5000;
    if (!searchStatus.hidden) searchStatus.textContent = "Не удалось обновить состояние поиска.";
  } finally {
    pollingSearch = false;
    searchTimer = setTimeout(pollSearch,document.hidden ? Math.max(nextPollMs,30000) : nextPollMs);
  }
}
document.addEventListener("visibilitychange", () => {
  if (!document.hidden) pollSearch();
});
function showLatestMessage() {
  if (isReadingSelection()) return;
  const latest = messages.lastElementChild;
  if (latest) latest.scrollIntoView({block:"end", behavior:"instant"});
  else conversation.scrollTop = conversation.scrollHeight;
}
function followsLatestMessage() {
  const latest = messages.lastElementChild;
  if (!latest) return true;
  const edge = latest.getBoundingClientRect().bottom;
  const viewport = conversation.getBoundingClientRect();
  return edge >= viewport.top && edge <= viewport.bottom + 48;
}
byId("stop-search").addEventListener("click",async () => {
  try {
    const result=await api("/api/search-stop",{method:"POST",headers:{"Content-Type":"application/json","X-JobRadar-CSRF":csrf},body:JSON.stringify({task_id:latestTask?.task_id})});
    byId("search-control-status").textContent=result.summary;
    if (result.outcome === "requested" || result.outcome === "already_requested") stopFeedbackTaskId = result.task_id;
    await pollSearch();
  } catch (error) { byId("search-control-status").textContent=error.message; }
});
function showError(message) {
  byId("error-text").textContent = message;
  byId("error").hidden = !message;
}
function controls() {
  input.disabled = busy || !csrf;
  send.disabled = busy || !csrf || !input.value.trim();
  conversation.setAttribute("aria-busy", busy ? "true" : "false");
  byId("status").textContent = busy ? "Ассистент готовит ответ…" : (csrf ? "" : "Подключаемся…");
  document.querySelectorAll("[data-message]").forEach(button => { button.disabled = busy || !csrf; });
}
function messageNode(message) {
  const row = document.createElement("article");
  row.className = `message ${message.role === "user" ? "user" : "assistant"}`;
  if (message.id) row.dataset.messageId = message.id;
  const avatar = document.createElement("span");
  avatar.className = "avatar"; avatar.setAttribute("aria-hidden", "true");
  avatar.textContent = message.role === "user" ? "ВЫ" : "◉";
  const body = document.createElement("div"); body.className = "message-body";
  const label = document.createElement("div"); label.className = "message-label";
  label.textContent = message.role === "user" ? "Вы" : "JobRadar";
  const content = document.createElement("div"); content.className = "message-content";
  appendTextWithLinks(content, message.content);
  body.append(label, content); row.append(avatar, body);
  return row;
}
function appendTextWithLinks(content, text) {
  // User, resume and model content are text, never executable HTML.
  const fragment = document.createDocumentFragment();
  let position = 0;
  for (const match of text.matchAll(/https?:\/\/[^\s<>"']+/g)) {
    const url = match[0].replace(/[),.;!?]+$/, "");
    fragment.append(document.createTextNode(text.slice(position, match.index)));
    const link = document.createElement("a"); link.href = url; link.textContent = url;
    link.target = "_blank"; link.rel = "noopener noreferrer";
    fragment.append(link); position = match.index + url.length;
  }
  fragment.append(document.createTextNode(text.slice(position)));
  content.replaceChildren(fragment);
}
function profilesView(profiles) {
  const container = byId("profiles"); container.replaceChildren();
  if (!profiles.length) {
    const note = document.createElement("p"); note.className = "muted";
    note.textContent = "Пока нет профилей. Создайте первый — просто расскажите о себе в чате.";
    container.append(note);
  }
  for (const profile of profiles) {
    const group = document.createElement("div"); group.className = "profile";
    const title = document.createElement("div"); title.className = "profile-name";
    title.textContent = profile.profession || "Профессиональный профиль"; group.append(title);
    for (const context of profile.contexts) {
      const line = document.createElement("div");
      line.className = "profile-context" + (context.is_active ? " active" : "");
      line.textContent = context.name || "Поисковый контекст";
      if (context.is_active) line.setAttribute("aria-current", "true");
      group.append(line);
    }
    container.append(group);
  }
}
function updateHistory(history, follow) {
  const existing = new Map([...messages.querySelectorAll("[data-message-id]")]
    .map(node => [Number(node.dataset.messageId), node]));
  for (const node of messages.querySelectorAll(".pending")) node.remove();
  for (const message of history.messages) {
    if (existing.has(message.id)) continue;
    const later = [...existing.keys()].find(id => id > message.id);
    messages.insertBefore(messageNode(message), existing.get(later) || null);
  }
  if (!existing.size) {
    nextBefore = history.next_before;
  } else if (existing.has(history.messages[0]?.id) &&
             Number(messages.firstElementChild?.dataset.messageId) === history.messages[0].id) {
    nextBefore = history.next_before;
  }
  byId("older").hidden = !nextBefore;
  byId("empty").hidden = messages.childElementCount > 0 || !byId("older").hidden;
  if (follow) showLatestMessage();
}

async function refresh() {
  const data = await api("/api/state");
  csrf = data.csrf_token;
  profilesView(data.profiles);
  byId("context-title").textContent = data.state.profession || "Общий диалог";
  byId("context-subtitle").textContent = data.state.context_name || "Обсудим ваш опыт и подходящую работу";
  if (isReadingSelection()) deferredHistory = data.history;
  else {
    deferredHistory = null;
    updateHistory(data.history, followsLatestMessage());
  }
  conversation.setAttribute("aria-busy", "false"); controls();
  pollSearch();
}
form.addEventListener("submit", async event => {
  event.preventDefault();
  if (busy || !csrf || !input.value.trim()) return;
  const text = input.value.trim(); busy = true; controls(); showError("");
  if (stopFeedbackTaskId === null) byId("search-control-status").textContent = "";
  byId("empty").hidden = true;
  const pending = messageNode({role:"user", content:text}); pending.classList.add("pending");
  messages.append(pending); showLatestMessage();
  try {
    await sendMessage(text);
    input.value = ""; input.style.height = "auto";
    await refresh();
  } catch (error) {
    pending.remove();
    showError(error.message + " Обновите историю перед повторной отправкой.");
  } finally {
    busy = false;
    controls();
    if (!isReadingSelection()) input.focus({preventScroll:true});
  }
});
input.addEventListener("keydown", event => {
  if (event.key === "Enter" && !event.shiftKey && !event.isComposing) {
    event.preventDefault(); form.requestSubmit();
  }
});
input.addEventListener("input", () => {
  input.style.height = "auto"; input.style.height = Math.min(input.scrollHeight, 175) + "px"; controls();
});
document.querySelectorAll("[data-message]").forEach(button => button.addEventListener("click", () => {
  input.value = button.dataset.message; controls(); input.focus();
}));
byId("refresh").addEventListener("click", async () => {
  if (busy) return;
  try { await refresh(); showError(""); } catch (error) { showError(error.message); }
});
byId("older").addEventListener("click", async () => {
  if (!nextBefore || loadingOlder || busy) return;
  loadingOlder = true; byId("older").disabled = true;
  try {
    const previousHeight = conversation.scrollHeight;
    const page = await api(`/api/history?before=${nextBefore}`);
    messages.prepend(...page.messages.map(messageNode));
    nextBefore = page.next_before; byId("older").hidden = !page.has_more;
    conversation.scrollTop += conversation.scrollHeight - previousHeight;
  } catch (error) { showError(error.message); }
  finally { loadingOlder = false; byId("older").disabled = false; }
});
refresh().catch(error => { showError(error.message); byId("status").textContent = "Нет связи с приложением"; });
