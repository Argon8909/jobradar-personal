"use strict";
const byId = id => document.getElementById(id);
const form = byId("chat-form"), input = byId("message"), send = byId("send");
const conversation = byId("conversation"), messages = byId("messages");
let csrf = null, busy = false, nextBefore = null, loadingOlder = false;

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
  const previews = new Map();
  let buffer = "", completed = false;
  function accept(line) {
    if (!line.trim()) return;
    const event = JSON.parse(line), data = event.data;
    if (event.event === "search_started") byId("status").textContent = "Поиск запущен";
    if (event.event === "search_progress") byId("status").textContent = `Поиск: получено ${data.collected_count}, оценено ${data.evaluated_count}`;
    if (event.event === "search_finished") byId("status").textContent = data.message;
    if (event.event === "search_results") {
      const old = previews.get(data.task_id);
      const unique = [...new Map(data.vacancies.map(item => [item.vacancy_id,item])).values()];
      const uncertain = [...new Map((data.uncertain_vacancies || []).map(item => [item.vacancy_id,item])).values()];
      if (unique.length || uncertain.length) {
        let text = `Промежуточные результаты поиска #${data.task_id}\n` + unique.map((item,index) =>
          `${index+1}. ${item.title} — ${item.assessment?.category || item.assessment?.decision || "Оценено"}\n${(item.assessment?.reasoning || "").slice(0,500)}\n${item.availability_warning || ""}\n${item.url || ""}`).join("\n\n");
        if (uncertain.length) text += "\n\nНеопределённые — в цель не засчитаны:\n" + uncertain.map(item => `${item.title} — Неопределённая\n${(item.assessment?.reasoning || "").slice(0,500)}\n${item.availability_warning || ""}\n${item.url || ""}`).join("\n\n");
        const node = messageNode({role:"assistant",content:text});
        node.dataset.searchPreview = data.task_id;
        if (old?.isConnected) old.replaceWith(node); else messages.append(node);
        previews.set(data.task_id,node);
      } else { old?.remove(); previews.delete(data.task_id); }
    }
    if (event.event === "assessment_progress") byId("status").textContent = data.message;
    if (event.event === "source_action_required") byId("status").textContent = "Откройте окно HH.ru и завершите проверку или вход. Поиск ожидает вашего действия.";
    if (event.event === "source_warning") byId("status").textContent = "Поиск продолжается…";
    if (event.event === "source_resumed") byId("status").textContent = "Продолжаем поиск…";
    if (event.event === "answer") {
      completed = true;
      if (data.error) throw new Error(data.answer);
      if (data.control) byId("search-control-status").textContent=data.answer;
      previews.forEach(node => node.remove());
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
let searchTimer = null, pollingSearch = false, displayedTaskId = null, renderedSummary = null;
async function pollSearch() {
  if (pollingSearch) return;
  pollingSearch = true;
  clearTimeout(searchTimer);
  let nextPollMs = 15000;
  try {
    const {task} = await api("/api/search-progress");
    const taskChanged = displayedTaskId !== (task?.task_id || null);
    displayedTaskId=task?.task_id || null;
    const active = task && ["pending","running"].includes(task.status);
    nextPollMs = active ? 1000 : 15000;
    byId("search-panel").hidden = !task;
    byId("stop-search").disabled = !task || !["pending","running"].includes(task.status) || Boolean(task.execution?.stop_requested);
    byId("stop-search").textContent = active && task.execution?.stop_requested ? "Останавливаем…" : "■ Остановить поиск";
    byId("stop-search").title = active ? "Мягкая остановка; полученные результаты сохранятся" : "Поиск не запущен";
    if (task) {
      const collector=task.execution?.collector || {}, analysis=task.execution?.analysis || {};
      const labels={planning:"планирование",pending:"ожидает",running:"выполняется",completed:"завершён",failed:"ошибка",cancelled:"остановлен"};
      byId("search-progress-label").textContent = `Поиск #${task.task_id}: ${labels[task.status] || task.status}. ` +
        `Collector: ${labels[collector.state] || "ожидает"}, сохранено ${collector.hh_saved || 0}. ` +
        `DeepSeek: ${labels[analysis.state] || "ожидает"}, оценено ${task.counts.evaluated_count}.`;
      if (task.execution?.stop_requested && ["pending","running"].includes(task.status)) byId("search-progress-label").textContent += " Остановка принята; ждём завершения начатых операций.";
      if (collector.notice?.event === "source_action_required") byId("search-progress-label").textContent += " Откройте браузер HH.ru и завершите проверку или вход.";
      if (taskChanged || renderedSummary !== task.summary) {
        byId("search-results").replaceChildren(messageNode({role:"assistant",content:task.summary}));
        renderedSummary = task.summary;
      }
    } else { renderedSummary = null; }
  } catch (_) {
    nextPollMs = 5000;
    if (!byId("search-panel").hidden) byId("search-progress-label").textContent = "Не удалось обновить состояние поиска; повторяем подключение…";
  } finally {
    pollingSearch = false;
    searchTimer = setTimeout(pollSearch,document.hidden ? Math.max(nextPollMs,30000) : nextPollMs);
  }
}
document.addEventListener("visibilitychange", () => {
  if (!document.hidden) pollSearch();
});
function showLatestMessage() {
  const latest = messages.lastElementChild;
  if (latest) latest.scrollIntoView({block:"end"});
  else conversation.scrollTop = conversation.scrollHeight;
}
byId("stop-search").addEventListener("click",async () => {
  try {
    const result=await api("/api/search-stop",{method:"POST",headers:{"Content-Type":"application/json","X-JobRadar-CSRF":csrf},body:JSON.stringify({task_id:displayedTaskId})});
    byId("search-control-status").textContent=result.summary;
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
  // User, resume and model content are text, never executable HTML.
  let position = 0;
  for (const match of message.content.matchAll(/https?:\/\/[^\s<>"']+/g)) {
    const url = match[0].replace(/[),.;!?]+$/, "");
    content.append(document.createTextNode(message.content.slice(position, match.index)));
    const link = document.createElement("a"); link.href = url; link.textContent = url;
    link.target = "_blank"; link.rel = "noopener noreferrer";
    content.append(link); position = match.index + url.length;
  }
  content.append(document.createTextNode(message.content.slice(position)));
  body.append(label, content); row.append(avatar, body);
  return row;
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
async function refresh() {
  const data = await api("/api/state");
  csrf = data.csrf_token;
  profilesView(data.profiles);
  byId("context-title").textContent = data.state.profession || "Общий диалог";
  byId("context-subtitle").textContent = data.state.context_name || "Обсудим ваш опыт и подходящую работу";
  messages.replaceChildren(...data.history.messages.map(messageNode));
  nextBefore = data.history.next_before;
  byId("older").hidden = !data.history.has_more;
  byId("empty").hidden = data.history.messages.length > 0 || data.history.has_more;
  showLatestMessage();
  conversation.setAttribute("aria-busy", "false"); controls();
  pollSearch();
}
form.addEventListener("submit", async event => {
  event.preventDefault();
  if (busy || !csrf || !input.value.trim()) return;
  const text = input.value.trim(); busy = true; controls(); showError("");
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
  } finally { busy = false; controls(); input.focus(); }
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
