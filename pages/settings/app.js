const $ = (id) => document.getElementById(id);
const bridge = window.AstrBotPluginView ?? window.AstrBotPluginPage;
const tabs = document.querySelectorAll("[data-view]");
const preferences = $("preferences");
const fields = preferences.elements;
const lists = { group_filter_list: $("group-list"), fallback_messages: $("message-list") };
const preferenceKeys = [...new Set(Array.from(fields, el => el.name).filter(Boolean)), ...Object.keys(lists)];
const kinds = { birthdays: "生日", custom_holidays: "节日" };
const defaults = {
  birthdays: {
    __template_key: "birthday", delivery_type: "group", target_session: "", platform_id: "",
    member_id: "", recipient: "", mention_member: false, calendar: "solar",
    month: 1, day: 1, leap_month: false, extra_info: "",
  },
  custom_holidays: {
    __template_key: "holiday", name: "", target_session: "", month: 1, day: 1,
    length_days: 1, aliases: [], description: "",
  },
};
let settings, draft, baseline, busy = false, view = "birthdays", historyLoaded = false;
let dirty = false;
let previewDateEdited = false;
let targets = [];
const rows = new Map();

function node(tag, text, className) {
  const el = document.createElement(tag);
  if (className) el.className = className;
  if (text != null) el.textContent = text;
  return el;
}

function icon(name) {
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  const use = document.createElementNS(svg.namespaceURI, "use");
  svg.setAttribute("class", "icon");
  svg.setAttribute("aria-hidden", "true");
  use.setAttribute("href", "#i-" + name);
  svg.append(use);
  return svg;
}

function status(text = "", error = false) {
  $("status").textContent = text;
  $("status").classList.toggle("error", error);
  $("status").hidden = !text;
  if (error) window.scrollTo(0, 0);
}

function updateControls() {
  $("workspace").inert = busy;
  $("workspace").setAttribute("aria-busy", String(busy));
  $("reload").disabled = busy || !bridge;
  $("save").disabled = busy || !dirty;
  $("dirty").hidden = !dirty;
  if (!draft) return;
  $("birthday-count").textContent = draft.birthdays.length;
  $("holiday-count").textContent = draft.custom_holidays.length;
  $("preview-hint").textContent = (dirty ? "包含未保存的修改。" : "按已保存的设置预览。") +
    "预览不会调用模型或发送消息，实际发送时还会跳过已发过的祝福。";
}

async function run(label, action) {
  if (busy) return;
  busy = true;
  updateControls();
  status("正在" + label + "…");
  try {
    const result = await action();
    status(result);
  } catch (error) {
    status(label + "失败。" + (error.message || String(error)), true);
  } finally {
    busy = false;
    updateControls();
  }
}

function changed() {
  $("save").querySelector("span").textContent = "保存更改";
  $("save").classList.remove("saved");
  dirty = JSON.stringify(draft) !== baseline;
  $("preview-result").replaceChildren();
  status();
  updateControls();
}

function dialog(title, description, confirmText, action, destructive = true) {
  $("dialog-title").textContent = title;
  $("dialog-description").textContent = description;
  $("rule-details").replaceChildren();
  $("cancel").hidden = !action;
  $("confirm").textContent = confirmText;
  $("confirm").classList.toggle("destructive", Boolean(action) && destructive);
  $("confirm").onclick = () => {
    $("dialog").close();
    action?.();
  };
  $("dialog").showModal();
}
$("cancel").onclick = $("close-dialog").onclick = () => $("dialog").close();

$("configure").onclick = () => document.querySelector('[data-view="preferences"]').click();
$("rules").onclick = $("show-targets").onclick = () => {
  dialog("发送规则", dirty ? "按当前草稿显示，保存后生效。" : "按已保存的设置显示。", "知道了");
  const box = $("rule-details");
  box.append(
    node("p", draft.group_filter_mode === "blacklist"
      ? "黑名单模式会排除名单内的群。以下是当前已发现且允许发送的群，定时发送前会更新群列表。"
      : "白名单模式只向名单里的群发送。"),
    node("p", "单独指定的群也受群名单限制。私聊生日只发给指定成员。"),
    node("p", draft.holiday_repeat_mode === "every-day"
      ? "多日节日在节日期间每天发送。" : "多日节日只在首日发送。"),
    node("h3", "按群名单发送的目标群（" + targets.length + "）"),
  );
  const targetList = node("ul");
  for (const target of targets) targetList.append(node("li", target));
  box.append(targetList);
};

function normalize(data) {
  let holidays = data.custom_holidays;
  if (!Array.isArray(holidays) || !Array.isArray(data.birthdays)) {
    throw new Error("请先在插件基础配置中检查生日和自定义节日的格式。");
  }
  if (holidays.some((item) => typeof item === "string")) {
    if (holidays.length % 2 || !holidays.every((item, i) =>
      typeof item === "string" && (i % 2 || /^\d{4}$/.test(item)))) {
      throw new Error("旧版节日的日期和名称未配对，或混用了不同格式。请在插件基础配置中修正。");
    }
    holidays = Array.from({length: holidays.length / 2}, (_, i) => ({
      month: Number(holidays[i * 2].slice(0, 2)),
      day: Number(holidays[i * 2].slice(2)),
      name: holidays[i * 2 + 1],
    }));
  }
  const result = Object.fromEntries(preferenceKeys.map(key => [key, structuredClone(data[key])]));
  for (const [kind, values] of Object.entries({birthdays: data.birthdays, custom_holidays: holidays})) {
    result[kind] = values.map((item, index) => {
      // Existing entries without a date need a selection before they can be saved.
      const entry = {...defaults[kind], month: 0, day: 0, ...item};
      const malformed = Object.entries(defaults[kind]).some(([key, fallback]) => {
        const value = entry[key];
        if (Array.isArray(fallback)) {
          return !Array.isArray(value) || value.some((alias) => typeof alias !== "string");
        }
        return typeof value !== typeof fallback;
      });
      if (!item || typeof item !== "object" || Array.isArray(item) || malformed) {
        throw new Error("请在插件基础配置中检查第 " + (index + 1) + " 条" + kinds[kind] + "的格式。");
      }
      return entry;
    });
  }
  return result;
}

function updateTargets() {
  const black = draft.group_filter_mode === "blacklist";
  const entries = new Set(draft.group_filter_list.map(id => id.trim()).filter(Boolean));
  if (black) {
    targets = settings.known_groups.filter(id => !entries.has(id) && !entries.has(id.split(":").pop()));
  } else {
    const sessions = Array.from(entries, id => id.includes(":") ? id : "aiocqhttp:GroupMessage:" + id);
    targets = [...new Set(sessions.filter(id => /^[^:]+:GroupMessage:.+$/.test(id)))];
  }
  $("groups").textContent = (black ? "黑名单" : "白名单") + " · " + targets.length + " 个目标群";
  $("show-targets").textContent = "查看目标群（" + targets.length + "）";
  $("group-count").textContent = entries.size;
  $("group-hint").textContent = black
    ? "下列群不会收到定时祝福。留空时会发给所有已发现的群，定时发送前会更新群列表。"
    : "只向下列群发送定时祝福。名单留空时不向群聊发送。";
  $("group-hint").classList.toggle("caution", black);
  $("no-groups").hidden = targets.length > 0 || view === "preferences";
  $("no-groups").textContent = black
    ? "当前没有可群发的已发现群。请检查黑名单和机器人加入的群。私聊生日不受影响。"
    : "白名单中还没有可发送的群。请在「设置」里添加群，私聊生日不受影响。";
  $("sessions").replaceChildren(...targets.map(id => new Option(id, id)));
  const platforms = new Set([...settings.platforms, ...targets.map(id => id.split(":")[0])]);
  $("platforms").replaceChildren(...Array.from(platforms, id => new Option(id, id)));
}

function updateSchedule() {
  $("trigger").textContent = draft.trigger_time || "--:--";
  $("timezone").textContent = draft.timezone.trim() || "待选时区";
  $("persona").textContent = "人格 · " + draft.persona_id;
  const missing = [];
  if (!settings.personas.includes(draft.persona_id)) missing.push("所选人格不可用，将使用备用文案");
  if (draft.llm_provider_id && !settings.providers.includes(draft.llm_provider_id)) {
    missing.push("所选模型不可用，将使用会话默认模型");
  }
  $("generation-hint").classList.toggle("caution", !!missing.length);
  $("generation-hint").textContent = missing.length
    ? missing.join("。") + "。"
    : "生日和节日共用所选人格。人格和模型来自 AstrBot。";
}

$("refresh-groups").onclick = () => run("刷新群列表", async () => {
  const notice = $("discovery");
  notice.hidden = false;
  notice.textContent = "正在获取机器人加入的群…";
  try {
    const result = await bridge.apiPost("groups/refresh", {});
    settings.known_groups = result.known_groups;
    $("known-groups").replaceChildren(...settings.known_groups.map(id => new Option(id, id)));
    updateTargets();
    $("preview-result").replaceChildren();
    notice.classList.toggle("caution", !result.refreshed);
    notice.textContent = (result.refreshed ? "已更新可选群。" : "部分群列表获取失败，已保留之前的记录。") +
      "目前已发现 " + settings.known_groups.length + " 个群。";
  } catch (error) {
    notice.hidden = true;
    throw error;
  }
});

function renderSettingList(key) {
  const list = lists[key];
  const isGroup = key === "group_filter_list";
  const label = isGroup ? "群" : "备用文案";
  list.replaceChildren();
  draft[key].forEach((value, index) => {
    const row = node("div");
    const input = node(isGroup ? "input" : "textarea");
    input.value = value;
    input.placeholder = isGroup ? "选择群或填写群会话 ID" : "填写一条备用祝福";
    input.setAttribute("aria-label", label + " " + (index + 1));
    const summary = node("small", null, "session-label");
    const showGroup = () => {
      const parts = input.value.trim().split(":GroupMessage:");
      summary.textContent = parts.length === 2 && parts[0] && parts[1] ? parts[0] + " · 群 " + parts[1] : "";
      input.title = input.value;
    };
    if (isGroup) {
      input.setAttribute("list", "known-groups");
      showGroup();
    } else input.rows = 2;
    input.oninput = () => {
      draft[key][index] = input.value;
      input.setCustomValidity("");
      if (isGroup) {
        showGroup();
        updateTargets();
      }
      changed();
    };
    const remove = node("button", null, "icon-button danger");
    remove.type = "button";
    remove.title = "移除" + label + " " + (index + 1);
    remove.setAttribute("aria-label", remove.title);
    remove.append(icon("trash"));
    remove.onclick = () => {
      draft[key].splice(index, 1);
      renderSettingList(key);
      if (isGroup) updateTargets();
      changed();
      (list.children[index]?.firstElementChild || $(isGroup ? "add-group" : "add-message")).focus();
    };
    row.append(input, remove);
    if (isGroup) row.append(summary);
    list.append(row);
  });
}

for (const [key, list] of Object.entries(lists)) {
  $(key === "group_filter_list" ? "add-group" : "add-message").onclick = () => {
    draft[key].push("");
    renderSettingList(key);
    list.lastElementChild.firstElementChild.focus();
    changed();
  };
}

function fillPreferences() {
  for (const [key, options] of [["persona_id", settings.personas], ["llm_provider_id", settings.providers]]) {
    const select = fields[key];
    select.replaceChildren();
    if (key === "llm_provider_id") select.add(new Option("跟随目标会话", ""));
    for (const id of options) select.add(new Option(id, id));
    if (draft[key] && !options.includes(draft[key])) select.add(new Option(draft[key] + "（不可用）", draft[key]));
  }
  for (const key of preferenceKeys) {
    if (lists[key]) renderSettingList(key);
    else if (fields[key].type === "checkbox") fields[key].checked = draft[key];
    else fields[key].value = draft[key];
  }
  fields.timezone.setCustomValidity("");
  $("refresh-groups").hidden = !settings.can_discover_groups;
  $("discovery").hidden = true;
  $("known-groups").replaceChildren(...settings.known_groups.map(id => new Option(id, id)));
  updateTargets();
  updateSchedule();
}

const zones = new Set(["Asia/Shanghai", "Asia/Hong_Kong", "Asia/Taipei", "UTC",
  ...(Intl.supportedValuesOf?.("timeZone") ?? [])]);
$("timezones").replaceChildren(...Array.from(zones, id => new Option(id, id)));
preferences.onsubmit = event => event.preventDefault();
preferences.oninput = event => {
  const field = event.target;
  if (!field.name) return;
  field.setCustomValidity("");
  if (field.type === "checkbox") draft[field.name] = field.checked;
  else if (field.type === "number") draft[field.name] = field.value === "" ? null : Number(field.value);
  else draft[field.name] = field.value;
  if (field.name === "group_filter_mode") updateTargets();
  else updateSchedule();
  changed();
};

async function load() {
  if (!bridge) throw new Error("请从 AstrBot 的「祝福管理」入口打开此页。");
  await bridge.ready();
  const next = await bridge.apiGet("settings");
  draft = normalize(next);
  settings = next;
  $("save").querySelector("span").textContent = "保存更改";
  $("save").classList.remove("saved");
  baseline = JSON.stringify(draft);
  dirty = false;
  historyLoaded = false;
  $("workspace").hidden = false;
  fillPreferences();
  previewDateEdited = false;
  $("start").value = settings.today;
  $("preview-result").replaceChildren();
  $("history-result").replaceChildren();
  selectView(view);
  if (view === "history") await loadHistory();
}

$("reload").onclick = () => {
  const reload = () => run("读取配置", load);
  if (!dirty) return reload();
  dialog("放弃未保存的修改？", "重新载入后，设置、生日和节日都会恢复为上次保存的内容。", "放弃并重载", reload);
};

function selectView(next) {
  view = next;
  for (const tab of tabs) {
    if (tab.dataset.view === view) tab.setAttribute("aria-current", "page");
    else tab.removeAttribute("aria-current");
  }
  $("entries").hidden = !kinds[view];
  preferences.hidden = view !== "preferences";
  $("configure").hidden = !preferences.hidden;
  $("no-groups").hidden = !preferences.hidden || targets.length > 0;
  $("preview").hidden = view !== "preview";
  $("history").hidden = view !== "history";
  if (view === "preview" && !previewDateEdited) {
    $("start").value = settings.today;
    if (draft.timezone !== settings.timezone) {
      try {
        $("start").value = new Intl.DateTimeFormat("sv-SE", {timeZone: draft.timezone.trim()}).format(new Date());
      } catch {
        // The plugin validates time zone names against its own time zone database.
      }
    }
  }
  if (kinds[view]) {
    const birthday = view === "birthdays";
    $("add").querySelector("span").textContent = "添加" + kinds[view];
    $("columns").firstElementChild.textContent = birthday ? "寿星" : "节日名称";
    $("search").value = "";
    $("search").placeholder = birthday ? "称呼、ID 或群号" : "节日、别名或群号";
    $("search").setAttribute("aria-label", "搜索" + $("search").placeholder);
    renderList();
  }
}
for (const tab of tabs) {
  tab.onclick = () => {
    if (tab.dataset.view === view) return;
    selectView(tab.dataset.view);
    window.scrollTo(0, 0);
    if (view === "history" && !historyLoaded) run("读取记录", loadHistory);
  };
}

function entryTitle(item) {
  if (view === "birthdays") return item.recipient.trim() || item.member_id.trim() || "未填写寿星";
  return item.name.trim() || "未命名节日";
}

function daysInMonth(item) {
  if (!Number.isInteger(item.month) || item.month < 1 || item.month > 12) return 0;
  return item.calendar === "lunar" ? 30 : new Date(2000, item.month, 0).getDate();
}

function updateSummary(item) {
  const row = rows.get(item);
  const birthday = view === "birthdays";
  const isPrivate = birthday && item.delivery_type === "private";
  const title = entryTitle(item);
  const heading = node("span", null, "identity");
  const badge = node("span", null, birthday ? "badge cake" : "badge gift");
  badge.append(icon(birthday ? "cake" : "gift"));
  const name = node("span", null, "name");
  name.append(node("strong", title));
  if (birthday && item.recipient.trim() && item.member_id) name.append(node("small", item.member_id));
  if (!birthday && item.aliases.length) name.append(node("small", item.aliases.join("、")));
  heading.append(badge, name);
  const lunar = item.calendar === "lunar";
  const date = node("span", null, "when");
  const valid = Number.isInteger(item.day) && item.day > 0 && item.day <= daysInMonth(item);
  date.append(node("span", lunar ? "农历" : "公历", "tag" + (lunar ? " lunar" : "")),
    node("span", valid ? (lunar && item.leap_month ? "闰" : "") + item.month + " 月 " + item.day + " 日" : "待选日期"));
  if (!birthday && item.length_days > 1) date.append(node("small", "共 " + item.length_days + " 天"));
  const destination = node("span", null, "destination");
  if (isPrivate) {
    destination.append(icon("user"), node("span", "私聊 · " + (item.platform_id || "待填平台")));
  } else {
    const session = item.target_session.trim();
    const group = session.replace(":GroupMessage:", " · ");
    destination.append(icon("group"), node("span", group || (birthday ? "待填目标群" : "按群名单发送")));
    if (birthday && item.mention_member && item.recipient.trim() !== "全群") {
      destination.append(node("span", "@ 寿星", "tag"));
    }
  }
  const arrow = icon("chevron");
  arrow.classList.add("arrow");
  row.replaceChildren(heading, date, destination, arrow);
}

function markOverrides() {
  // The calendar keeps the last entry for each holiday name or birthday identity.
  const birthday = view === "birthdays";
  const last = new Map();
  const warnings = new Map();
  for (const [item, row] of rows) {
    let key;
    if (birthday) {
      const target = item.delivery_type === "private" ? item.platform_id.trim() : item.target_session.trim();
      const member = item.member_id.trim();
      key = target && member && JSON.stringify([item.delivery_type, target, member,
        item.calendar, item.month, item.day, item.calendar === "lunar" && item.leap_month]);
    } else {
      key = item.name.trim();
    }
    if (!key) continue;
    if (last.has(key)) {
      const reason = birthday ? "成员、日期和发送目标相同" : "节日名称相同";
      warnings.set(last.get(key), reason + "，这条设置已被后面的条目覆盖。");
      warnings.set(row, reason + "，仅这条设置生效。");
    }
    last.set(key, row);
  }
  for (const row of rows.values()) {
    const warning = row.querySelector(".override");
    const text = warnings.get(row);
    if (!text) warning?.remove();
    else if (!warning) row.append(node("span", text, "override"));
    else if (warning.textContent !== text) warning.textContent = text;
  }
}

function renderList() {
  const list = $("list");
  list.replaceChildren();
  rows.clear();
  const isEmpty = draft[view].length === 0;
  $("entries").classList.toggle("is-empty", isEmpty);
  $("search").parentElement.hidden = isEmpty;
  if (isEmpty) $("search").value = "";
  $("add").disabled = draft[view].length >= 500;
  $("add").title = $("add").disabled ? "最多可添加 500 条" : "";
  const fragment = document.createDocumentFragment();
  for (const [index, item] of draft[view].entries()) {
    const article = node("article");
    const row = node("button", null, "row summary");
    row.type = "button";
    row.setAttribute("aria-expanded", "false");
    row.id = "entry-" + index;
    rows.set(item, row);
    updateSummary(item);
    row.onclick = () => {
      if (row.getAttribute("aria-expanded") === "true") {
        row.setAttribute("aria-expanded", "false");
        article.querySelector("form").remove();
      } else {
        edit(item);
      }
    };
    article.append(row);
    fragment.append(article);
  }
  list.append(fragment, node("div", null, "empty"));
  markOverrides();
  filterList();
}

function filterList() {
  const query = $("search").value.trim().toLowerCase();
  let count = 0;
  for (const [item, row] of rows) {
    const values = view === "birthdays"
      ? [item.recipient, item.member_id, item.delivery_type === "private" ? item.platform_id : item.target_session]
      : [item.name, ...item.aliases, item.target_session];
    const visible = !query || values.some((value) => value.toLowerCase().includes(query));
    row.parentElement.hidden = !visible;
    if (visible) count++;
  }
  $("columns").hidden = count === 0;
  const empty = $("list").lastElementChild;
  empty.hidden = count > 0;
  if (count) return;
  const birthday = view === "birthdays";
  const badge = node("span", null, "empty-icon");
  badge.append(icon(query ? "search" : birthday ? "cake" : "gift"));
  empty.replaceChildren(badge, node("h3", query ? "没有匹配的条目" : birthday ? "还没有添加生日" : "还没有自定义节日"));
  if (query) {
    const clear = node("button", "清空搜索", "text-button");
    clear.onclick = () => { $("search").value = ""; filterList(); $("search").focus(); };
    empty.append(clear);
  } else {
    empty.append(node("p", birthday
      ? "为寿星选择公历或农历生日，发到群里或私聊。"
      : "内置节日已生效。你还可以添加纪念日，或用同名设置覆盖内置节日。"));
  }
}

$("search").oninput = filterList;
$("add").onclick = () => {
  const item = structuredClone(defaults[view]);
  draft[view].push(item);
  $("search").value = "";
  changed();
  renderList();
  edit(item, view === "birthdays" ? "delivery_type" : "name");
};

function issue(item, kind) {
  const birthday = kind === "birthdays";
  const group = item.target_session.trim();
  const privateChat = birthday && item.delivery_type === "private";
  if (!birthday && !item.name.trim()) return ["name", "请填写节日名称。"];
  if (privateChat) {
    if (!item.platform_id.trim() || item.platform_id.includes(":")) {
      return ["platform_id", "请填写平台实例 ID，只需要会话 ID 的第一段。"];
    }
  } else if ((birthday || group) && !/^[^:]+:GroupMessage:.+$/.test(group)) {
    return ["target_session", "请填写完整群会话 ID，格式为「平台实例:GroupMessage:群号」。"];
  }
  if (birthday && !item.member_id.trim()) return ["member_id", "请填写寿星的成员 ID。"];
  if (birthday && !["group", "private"].includes(item.delivery_type)) return ["delivery_type", "请选择发送方式。"];
  if (birthday && !["solar", "lunar"].includes(item.calendar)) return ["calendar", "请选择历法。"];
  const maximum = daysInMonth(item);
  if (!maximum) return ["month", "请选择月份。"];
  if (!Number.isInteger(item.day) || item.day < 1 || item.day > maximum) {
    return ["day", "这个月最多有 " + maximum + " 天，请重新选择日期。"];
  }
  if (!birthday && (!Number.isInteger(item.length_days) || item.length_days < 1 || item.length_days > 366)) {
    return ["length_days", "持续天数必须是 1 到 366 之间的整数。"];
  }
}

function edit(item, focusKey, errorText) {
  const row = rows.get(item);
  const open = $("list").querySelector('[aria-expanded="true"]');
  if (open) {
    open.setAttribute("aria-expanded", "false");
    open.nextElementSibling.remove();
  }
  row.setAttribute("aria-expanded", "true");
  const birthday = view === "birthdays";
  const form = $("editor").content.firstElementChild.cloneNode(true);
  form.setAttribute("aria-labelledby", row.id);
  form.querySelectorAll(birthday ? '[data-for="holiday"]' : '[data-for="birthday"], [data-for="lunar"]').forEach((el) => el.remove());
  const info = form.querySelector("textarea");
  info.name = birthday ? "extra_info" : "description";
  info.placeholder = birthday ? "例如对方的兴趣、你们的关系或想说的话" : "写下节日的来历或想传达的心意";
  if (!birthday) {
    form.querySelector("[data-month]").textContent = "开始月份（公历）";
    form.querySelector("[data-day]").textContent = "开始日";
    form.querySelector("[data-info]").textContent = "附加说明";
  }
  const fields = form.elements;
  for (let m = 1; m <= 12; m++) fields.month.add(new Option(m + " 月", m));
  const note = form.querySelector(".date-note");
  function updateDate() {
    const lunar = item.calendar === "lunar";
    const max = daysInMonth(item);
    fields.day.disabled = !max;
    if (fields.day.options.length !== max) {
      fields.day.replaceChildren();
      for (let d = 1; d <= max; d++) fields.day.add(new Option(d + " 日", d));
    }
    fields.day.value = item.day;
    note.classList.toggle("invalid", fields.day.value === "");
    if (fields.day.value === "") {
      note.textContent = max ? "请为当前月份选择有效日期。" : "请先选择月份。";
    } else if (lunar) {
      note.textContent = item.leap_month ? "没有对应闰月的年份会跳过。" : "按农历日期发送，同名闰月不会重复发送。";
    } else if (!birthday && item.length_days > 1) {
      note.textContent = draft.holiday_repeat_mode === "every-day"
        ? "包含开始当天，节日期间每天发送。" : "包含开始当天，当前设置只在首日发送。";
    } else {
      note.textContent = item.month === 2 && item.day === 29 ? "公历 2 月 29 日只在闰年生效。" : "";
    }
    note.hidden = !note.textContent;
  }
  function updateVisibility() {
    const privateChat = item.delivery_type === "private";
    for (const el of form.querySelectorAll("label[data-for]")) {
      const kind = el.dataset.for;
      el.hidden = (kind === "private" && !privateChat) || (kind === "group" && privateChat) ||
        (kind === "lunar" && item.calendar !== "lunar") ||
        (el.classList.contains("check") && kind === "group" && item.recipient.trim() === "全群");
      el.querySelector("input, select").disabled = el.hidden;
    }
  }
  for (const field of form.querySelectorAll("[name]")) {
    const value = item[field.name];
    if (field.type === "checkbox") field.checked = value;
    else field.value = field.name === "aliases" ? value.join("，") : value;
  }
  updateVisibility();
  updateDate();
  form.oninput = (event) => {
    const field = event.target;
    const key = field.name;
    if (field.type === "checkbox") item[key] = field.checked;
    else if (["month", "day", "length_days"].includes(key)) item[key] = field.value ? Number(field.value) : null;
    else if (key === "aliases") item.aliases = field.value.split(/[,，]/).map((s) => s.trim()).filter(Boolean);
    else item[key] = field.value;
    if (["calendar", "delivery_type", "recipient"].includes(key)) updateVisibility();
    if (["calendar", "month", "day", "leap_month", "length_days"].includes(key)) updateDate();
    if (field.hasAttribute("aria-invalid") || key === "delivery_type" || key === "calendar" || key === "month") {
      form.querySelector(".field-error")?.remove();
      const invalid = form.querySelector("[aria-invalid]");
      invalid?.removeAttribute("aria-invalid");
      invalid?.removeAttribute("aria-describedby");
    }
    if (key !== "extra_info" && key !== "description") {
      updateSummary(item);
      markOverrides();
    }
    changed();
  };

  form.onsubmit = (event) => {
    event.preventDefault();
    row.click();
    row.focus();
  };
  form.querySelector("[data-delete]").onclick = () => {
    dialog("删除这条" + kinds[view] + "？", "将从草稿中移除「" + entryTitle(item) + "」。保存更改后生效。", "删除", () => {
      const index = draft[view].indexOf(item);
      draft[view].splice(index, 1);
      changed();
      renderList();
      const next = [...rows.values()].find((button, i) => i >= index && !button.parentElement.hidden);
      (next || $("add")).focus();
    });
  };
  row.after(form);
  if (focusKey) {
    const input = fields.namedItem(focusKey);
    if (errorText) {
      const error = node("small", errorText, "field-error");
      error.id = "current-error";
      error.setAttribute("role", "alert");
      input.setAttribute("aria-invalid", "true");
      input.setAttribute("aria-describedby", error.id);
      input.parentElement.append(error);
    }
    input.focus({preventScroll: true});
  }
  if (errorText) fields.namedItem(focusKey).scrollIntoView({block: "center"});
  else row.scrollIntoView({block: "start"});
}

function validateDraft() {
  const groupInputs = lists.group_filter_list.querySelectorAll("input");
  for (const input of groupInputs) {
    const value = input.value.trim();
    const invalid = value.includes(":") && !/^[^:]+:GroupMessage:.+$/.test(value);
    input.setCustomValidity(invalid ? "请填写群号或完整群会话 ID，不能填写私聊会话。" : "");
  }
  fields.timezone.setCustomValidity(fields.timezone.value.trim() ? "" : "请选择或填写时区。");
  const invalid = preferences.querySelector(":invalid");
  if (invalid) {
    selectView("preferences");
    if (invalid.closest("details")) $("advanced").open = true;
    invalid.scrollIntoView({block: "center"});
    invalid.reportValidity();
    return false;
  }
  for (const kind of Object.keys(kinds)) {
    for (const item of draft[kind]) {
      const problem = issue(item, kind);
      if (!problem) continue;
      selectView(kind);
      status();
      edit(item, ...problem);
      return false;
    }
  }
  return true;
}

function cleanedDraft() {
  return {
    ...draft, timezone: draft.timezone.trim(),
    group_filter_list: [...new Set(draft.group_filter_list.map(value => value.trim()).filter(Boolean))],
    fallback_messages: draft.fallback_messages.map(value => value.trim()).filter(Boolean),
  };
}

$("save").onclick = () => {
  if (!dirty || !validateDraft()) return;
  const payload = cleanedDraft();
  const save = () => run("保存", async () => {
    const result = await bridge.apiPost("settings/save", {...payload, revision: settings.revision});
    settings = {...settings, ...structuredClone(payload), ...result};
    draft = payload;
    fillPreferences();
    baseline = JSON.stringify(draft);
    dirty = false;
    historyLoaded = false;
    $("save").querySelector("span").textContent = "已保存";
    $("save").classList.add("saved");
    if (view === "history") {
      try {
        await loadHistory();
      } catch {
        return "设置已保存。发送记录暂时无法更新，请点「刷新记录」重试。";
      }
    }
  });
  const switching = settings.group_filter_mode !== "blacklist";
  const clearing = settings.group_filter_list.length && !payload.group_filter_list.length;
  if (draft.group_filter_mode === "blacklist" && (switching || clearing)) {
    dialog(switching ? "确认启用黑名单？" : "确认清空黑名单？",
      (payload.group_filter_list.length ? "名单里的群会被排除，其余已发现的群都会收到定时祝福。" : "所有已发现的群都会收到定时祝福。") +
      "当前有 " + targets.length + " 个目标群，之后新发现的群也会收到。", "确认保存", save, false);
  } else save();
};

function renderPage(container, items, buildRow) {
  container.replaceChildren();
  const more = node("button", "", "text-button more");
  let offset = 0;
  const appendRows = () => {
    const fragment = document.createDocumentFragment();
    const end = Math.min(offset + 30, items.length);
    while (offset < end) fragment.append(buildRow(items[offset++]));
    container.append(fragment);
    if (offset < items.length) {
      more.textContent = "显示更多（还有 " + (items.length - offset) + " 条）";
      container.append(more);
    } else more.remove();
  };
  more.onclick = appendRows;
  appendRows();
}

function resultRow(type, title, date, target) {
  const details = node("details", null, "result-row");
  const summary = node("summary");
  const name = node("div", null, "result-name");
  name.append(node("span", type, "tag " + (type === "生日" ? "cake" : "gift")), node("strong", title));
  const dest = node("span", target, "result-target");
  const arrow = icon("chevron");
  arrow.classList.add("arrow");
  summary.append(node("time", date), name, dest, arrow);
  details.append(summary);
  return details;
}

$("preview-form").oninput = (event) => {
  if (event.target.id === "start") previewDateEdited = true;
  $("preview-result").replaceChildren();
  status();
};
$("preview-form").onsubmit = (event) => {
  event.preventDefault();
  if (!validateDraft()) return;
  run("生成预览", async () => {
    const result = await bridge.apiPost("preview", {
      settings: cleanedDraft(), start: $("start").value, days: Number($("days").value),
    });
    const box = $("preview-result");
    if (!result.items.length) {
      box.replaceChildren(node("p", "这段时间没有安排，请尝试更长的预览范围。", "empty"));
      return;
    }
    const blocked = result.items.filter((row) => !row.targets.length).length;
    renderPage(box, result.items, (item) => {
      const targets = item.targets;
      let target = targets.length + " 个群";
      if (targets.length === 1) {
        target = targets[0].replace(":GroupMessage:", " · 群 ").replace(":FriendMessage:", " · 私聊 ");
      } else if (!targets.length) {
        target = item.target_session ? "目标群被名单过滤" : "没有可发送的群";
      }
      const row = resultRow(item.type, item.name, item.date, target);
      if (!targets.length) row.classList.add("blocked");
      const content = node("div", null, "result-body");
      if (item.length_days > 1) content.append(node("p", "节期第 " + (item.day_offset + 1) + " 天，共 " + item.length_days + " 天"));
      content.append(node("h3", "发送目标"));
      if (targets.length) {
        content.append(node("pre", targets.join("\n"), "targets"));
      } else if (item.target_session) {
        content.append(node("p", item.target_session + " " + (draft.group_filter_mode === "blacklist" ? "在黑名单中。" : "不在白名单中。")));
      } else {
        content.append(node("p", $("no-groups").textContent));
      }
      content.append(node("h3", targets.length > 1 ? "提示词示例（第一个群）" : "提示词"), node("pre", item.prompt));
      row.append(content);
      return row;
    });
    let count = result.truncated ? "仅展示前 " + result.items.length + " 条" : "共 " + result.items.length + " 条安排";
    if (blocked) count += "，其中 " + blocked + " 条没有发送目标";
    box.prepend(node("p", count + "。展开可查看目标和提示词。", "result-count"));
  });
};

async function loadHistory() {
  const records = await bridge.apiGet("history");
  const box = $("history-result");
  historyLoaded = true;
  if (!records.length) {
    box.replaceChildren(node("p", "还没有成功发送的记录。", "empty"));
    return;
  }
  const formatter = new Intl.DateTimeFormat("zh-CN", {
    timeZone: settings.timezone, year: "numeric", month: "2-digit", day: "2-digit",
    hour: "2-digit", minute: "2-digit", hourCycle: "h23",
  });
  renderPage(box, records, (item) => {
    const date = new Date(item.sent_at);
    const type = item.type || (item.key.startsWith("birthday-") ? "生日" : "节日");
    const channel = item.delivery_type === "private" ? "私聊" : item.delivery_type === "group" ? "群" : "会话";
    const row = resultRow(type, item.name || "历史" + type,
      Number.isNaN(date.getTime()) ? item.sent_at : formatter.format(date),
      channel + " · " + item.group);
    const content = node("div", null, "result-body");
    content.append(node("h3", "记录标识"), node("pre", item.key));
    row.append(content);
    return row;
  });
}

$("history-refresh").onclick = () => run("读取记录", loadHistory);
run("读取配置", load);
