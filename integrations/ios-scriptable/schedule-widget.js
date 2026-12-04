// Variables used by Scriptable.
// icon-color: blue; icon-glyph: calendar;

const SCRIPT_VERSION = "1.0.4";
const SCHEDULE_CHECK_ACTION = "check-schedule";
const UPDATE_LINK_PARAMETER = "scheduleWidgetUpdate";
const UPDATE_REPO = "nolllerrr/schedule";
const UPDATE_ASSET = "schedule-widget.js";
const UPDATE_INDEX = `https://api.github.com/repos/${UPDATE_REPO}/releases?per_page=30`;
const UPDATE_CACHE_KEY = [UPDATE_INDEX];
const MAX_UPDATE_BYTES = 256_000;
const BACKUP_SUFFIX = " (резервная копия).js";
const MINUTE = 60_000;
const DAY = 1_440 * MINUTE;
const CHECK_INTERVAL = 15 * MINUTE;
const RETENTION = 14 * DAY;
const CACHE_LIMIT = 96;
const CACHE_VERSION = 1;
const MAX_BODY = 256_000;
const MAX_CACHE_KB = 1_024;
const MAX_SETTINGS_KB = 16;
const MODES = ["auto", "today", "tomorrow"];
const THEMES = ["auto", "light", "dark"];
const FAMILIES = ["small", "medium", "large", "accessoryRectangular", "accessoryCircular", "accessoryInline"];
const DAY_STATUSES = ["available", "no_lessons", "not_published"];
const DEFAULTS = { apiBase: "", group: "", subgroup: "", timezone: "Europe/Moscow", mode: "auto", theme: "auto", telegramUrl: "" };

function parseWidgetParameter(input) {
  if (!input?.trim()) return {};
  const overrides = {};
  for (const [index, field] of input.trim().split(";").entries()) {
    if (!field.trim()) continue;
    const separator = field.indexOf("=");
    const key = separator < 0 && index === 0 ? "group" : field.slice(0, separator).trim();
    const value = (separator < 0 ? field : field.slice(separator + 1)).trim();
    if (separator < 0 && index !== 0 || !["group", "subgroup", "mode", "theme"].includes(key) || key in overrides) {
      throw new Error("Неверный параметр виджета");
    }
    if (key === "group" && (!value || value.length > 128) || key === "subgroup" && value.length > 64 ||
        key === "mode" && !MODES.includes(value) || key === "theme" && !THEMES.includes(value)) {
      throw new Error("Неверное значение параметра");
    }
    overrides[key] = value;
  }
  return overrides;
}

function normalizeBase(value) {
  const base = value.trim().replace(/\/+$/, "");
  // Scriptable's JavaScriptCore environment has no browser URL constructor.
  const match = /^https:\/\/((?:[a-z0-9-]+\.)*[a-z0-9-]+|\[[a-f0-9:]+\])(?::(\d{1,5}))?(\/[-a-z0-9._~/%]*)?$/i.exec(base);
  if (!match || match[2] && (+match[2] < 1 || +match[2] > 65_535) || /%(?![a-f0-9]{2})/i.test(base)) return "";
  return `https://${match[1].toLowerCase()}${match[2] ? `:${match[2]}` : ""}${match[3] || ""}`;
}

function normalizeTelegram(value) {
  const name = /^(?:https:\/\/t\.me\/|@)?([A-Za-z][A-Za-z0-9_]{4,31})\/?$/i.exec(value.trim())?.[1];
  return name ? `https://t.me/${name}` : "";
}

const dateFormatters = new Map();
function localParts(now, timezone) {
  if (!dateFormatters.has(timezone)) {
    dateFormatters.set(timezone, new Intl.DateTimeFormat("en-GB", {
      timeZone: timezone, calendar: "gregory", numberingSystem: "latn",
      year: "numeric", month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit", hourCycle: "h23",
    }));
  }
  return Object.fromEntries(dateFormatters.get(timezone).formatToParts(now).map(part => [part.type, part.value]));
}

function dateAt(now, timezone) {
  const { year, month, day } = localParts(now, timezone);
  return `${year.padStart(4, "0")}-${month}-${day}`;
}

function timeAt(now, timezone) {
  const { hour, minute } = localParts(now, timezone);
  return `${hour}:${minute}`;
}

function shiftDate(date, days) {
  const value = new Date(`${date}T00:00:00Z`);
  value.setUTCDate(value.getUTCDate() + days);
  return value.toISOString().slice(0, 10);
}

function midnightAfter(now, timezone) {
  const date = dateAt(now, timezone);
  let low = Math.floor(now / MINUTE);
  let high = low + 27 * 60;
  while (high - low > 1) {
    const mid = Math.floor((low + high) / 2);
    if (dateAt(mid * MINUTE, timezone) === date) low = mid;
    else high = mid;
  }
  return high * MINUTE;
}

function isDate(value) {
  return typeof value === "string" && /^\d{4}-\d{2}-\d{2}$/.test(value) &&
    Number.isFinite(Date.parse(value)) && shiftDate(value, 0) === value;
}

function instant(value) {
  return typeof value === "string" && /^\d{4}-\d{2}-\d{2}T(?:[01]\d|2[0-3]):[0-5]\d:[0-5]\d(?:\.\d+)?(?:Z|[+-](?:[01]\d|2[0-3]):[0-5]\d)$/.test(value) &&
    isDate(value.slice(0, 10)) ? Date.parse(value) : NaN;
}

function isTimezone(value) {
  if (typeof value !== "string" || !/^[A-Za-z_][A-Za-z_0-9+/-]{0,79}$/.test(value)) return false;
  try {
    new Intl.DateTimeFormat("en-GB", { timeZone: value });
    return true;
  } catch {
    return false;
  }
}

function isGroup(group) {
  return typeof group?.id === "string" && group.id.length > 0 && group.id.length <= 128 && typeof group.name === "string" && !!group.name.trim();
}

function isFreshness(value) {
  return ["fresh", "stale", "unknown"].includes(value?.status) &&
    ["available", "unavailable", "unknown"].includes(value.source_status) &&
    (value.last_updated_at === null || Number.isFinite(instant(value.last_updated_at)));
}

function nullableText(value) {
  return value === null || typeof value === "string";
}

function isLesson(lesson, date) {
  return lesson?.date === date && (lesson.number === null || Number.isSafeInteger(lesson.number)) &&
    Number.isSafeInteger(lesson.position) && typeof lesson.label === "string" && typeof lesson.discipline === "string" &&
    nullableText(lesson.teacher) && nullableText(lesson.room) && nullableText(lesson.replacement) &&
    [lesson.start_at, lesson.end_at].every(value => value === null || Number.isFinite(instant(value)) && value.slice(0, 10) === date) &&
    Array.isArray(lesson.segments) && lesson.segments.every(segment => typeof segment?.discipline === "string" &&
      nullableText(segment.room) && nullableText(segment.teacher) && nullableText(segment.subgroup));
}

function validateGroups(data) {
  return isTimezone(data?.timezone) && isFreshness(data.freshness) && Array.isArray(data.groups) && data.groups.every(isGroup);
}

function validateDay(data, groupId, date) {
  return isGroup(data?.group) && data.group.id === groupId && data.date === date && isDate(date) &&
    isTimezone(data.timezone) && isFreshness(data.freshness) && DAY_STATUSES.includes(data.status) &&
    Array.isArray(data.lessons) && (data.status === "available") === (data.lessons.length > 0) &&
    data.lessons.every(lesson => isLesson(lesson, date));
}

function validateNext(data, groupId, date) {
  return isGroup(data?.group) && data.group.id === groupId && data.date === date && isDate(date) &&
    isTimezone(data.timezone) && isFreshness(data.freshness) && DAY_STATUSES.includes(data.status) &&
    isDate(data.searched_through) && data.searched_through >= date &&
    (data.current === null || isLesson(data.current, date)) &&
    (data.next === null || isDate(data.next?.date) && data.next.date >= date && data.next.date <= data.searched_through &&
      isLesson(data.next, data.next.date));
}

function uniqueText(values) {
  return [...new Set(values.map(value => value?.trim()).filter(Boolean))].join(" / ");
}

function selectLessons(lessons, subgroup) {
  const ordered = [...lessons].sort((left, right) => left.position - right.position);
  if (!subgroup) return ordered;
  return ordered.flatMap(lesson => {
    if (!lesson.segments.length) return [lesson];
    const segments = lesson.segments.filter(segment => segment.subgroup === null || segment.subgroup === subgroup);
    if (!segments.length) return [];
    return [{ ...lesson, segments, discipline: uniqueText(segments.map(segment => segment.discipline)),
      teacher: uniqueText(segments.map(segment => segment.teacher)), room: uniqueText(segments.map(segment => segment.room)) }];
  });
}

function lessonEnd(lesson) {
  const end = instant(lesson.end_at);
  return end <= instant(lesson.start_at) ? NaN : end;
}

function lessonState(lesson, now) {
  const start = instant(lesson.start_at);
  const end = lessonEnd(lesson);
  if (start > now) return "upcoming";
  if (start <= now && end > now) return "current";
  if (end <= now) return "finished";
  return "unknown";
}

function cacheFilename(key) {
  const identity = JSON.stringify(key);
  let hash = 2166136261;
  for (let i = 0; i < identity.length; i++) hash = Math.imul(hash ^ identity.charCodeAt(i), 16777619);
  return `${(hash >>> 0).toString(16).padStart(8, "0")}.json`;
}

function writeLocalJson(files, path, value) {
  const temporary = `${path}.${Date.now()}-${Math.random().toString(36).slice(2)}.tmp`;
  try {
    files.writeString(temporary, JSON.stringify(value));
    files.move(temporary, path);
  } finally {
    if (files.fileExists(temporary)) files.remove(temporary);
  }
}

function makeCache(files, folder) {
  const pathFor = key => files.joinPath(folder, cacheFilename(key));
  return {
    get(key, validate, now) {
      try {
        const path = pathFor(key);
        if (!files.fileExists(path) || files.fileSize(path) > MAX_CACHE_KB) return null;
        const record = JSON.parse(files.readString(path));
        if (record.version !== CACHE_VERSION || record.identity !== JSON.stringify(key) ||
            !Number.isFinite(record.checkedAt) || !Number.isFinite(record.retryAt) ||
            record.checkedAt > now || now - record.checkedAt >= RETENTION && record.data !== null ||
            ![null, "api", "offline", "group"].includes(record.issue) || !nullableText(record.etag) ||
            (record.data === null ? record.retryAt <= now : !validate(record.data))) return null;
        return record;
      } catch {
        return null;
      }
    },
    set(key, record, now = Date.now()) {
      try {
        if (!files.fileExists(folder)) files.createDirectory(folder, true);
        const path = pathFor(key);
        writeLocalJson(files, path, { ...record, version: CACHE_VERSION, identity: JSON.stringify(key) });
        const entries = files.listContents(folder).filter(name => /^[a-f0-9]{8}\.json(?:\.\d+-[a-z0-9]*\.tmp)?$/.test(name))
          .map(name => {
            const path = files.joinPath(folder, name);
            return { path, temporary: name.endsWith(".tmp"), modified: files.modificationDate(path)?.getTime() ?? now };
          }).sort((left, right) => right.modified - left.modified);
        let retained = 0;
        for (const entry of entries) {
          if (entry.path === path) continue;
          if (entry.temporary ? now - entry.modified >= DAY : now - entry.modified >= RETENTION || ++retained >= CACHE_LIMIT) {
            files.remove(entry.path);
          }
        }
      } catch {
        // A disk failure should not prevent displaying the in-memory result.
      }
    },
  };
}

function httpHeader(headers, name) {
  const value = Object.entries(headers || {}).find(([key]) => key.toLowerCase() === name)?.[1];
  return typeof value === "string" || typeof value === "number" ? String(value) : null;
}

function retryTime(headers, now) {
  const value = httpHeader(headers, "retry-after");
  const target = /^\d+$/.test(value || "") ? now + Number(value) * 1000 : Date.parse(value);
  return Number.isFinite(target) ? Math.max(now + MINUTE, Math.min(target, now + DAY)) : now + 5 * MINUTE;
}

function networkIssue(error) {
  return Number(error?.code) === -1009 || /-1009\b|\b(?:ENETDOWN|ENETUNREACH|offline)\b|not connected to the internet|нет подключения к интернету|не подключ[её]н к интернету/i
    .test(String(error?.message ?? error)) ? "offline" : "api";
}

function responseJson(body) {
  if (typeof body !== "string" || body.length > MAX_BODY) return null;
  try {
    return JSON.parse(body);
  } catch {
    return null;
  }
}

async function loadResource({ url, key, validate, request, cache, now, force = false, cacheOnly = false }) {
  const saved = cache.get(key, validate, now);
  if (cacheOnly || saved && (saved.retryAt > now || !force && !saved.issue && now - saved.checkedAt < CHECK_INTERVAL)) return saved;
  const headers = { Accept: "application/json" };
  if (saved?.etag) headers["If-None-Match"] = saved.etag;
  let issue = "api";
  let retryAt = now + 5 * MINUTE;
  let record;
  let response;
  try {
    response = await request(url, headers);
  } catch (error) {
    issue = networkIssue(error);
  }
  if (response) {
    const etag = httpHeader(response.headers, "etag");
    if (response.status === 304 && saved?.data && saved.etag) {
      record = { data: saved.data, checkedAt: now, etag: etag || saved.etag, retryAt: 0, issue: null };
    } else if (response.status === 200) {
      const data = responseJson(response.body);
      if (validate(data)) record = { data, checkedAt: now, etag, retryAt: 0, issue: null };
    } else if (response.status === 429 || response.status === 503) {
      retryAt = retryTime(response.headers, now);
    } else if (response.status === 404 && responseJson(response.body)?.error?.code === "group_not_found") {
      issue = "group";
      retryAt = now + CHECK_INTERVAL;
    }
  }
  record ??= { data: saved?.data ?? null, checkedAt: saved?.checkedAt ?? 0, etag: saved?.etag ?? null, retryAt, issue };
  record.version = CACHE_VERSION;
  cache.set(key, record, now);
  return record;
}

function upcomingLessons(lessons, now) {
  return lessons.filter(lesson => lessonState(lesson, now) === "upcoming")
    .sort((left, right) => instant(left.start_at) - instant(right.start_at) || left.position - right.position);
}

function datedResponseIsNewer(day, forecast) {
  if (!day?.data || !forecast?.data) return false;
  const daySourceAt = instant(day.data.freshness.last_updated_at);
  const forecastSourceAt = instant(forecast.data.freshness.last_updated_at);
  if (Number.isFinite(daySourceAt) && Number.isFinite(forecastSourceAt) && daySourceAt !== forecastSourceAt) {
    return daySourceAt > forecastSourceAt;
  }
  return day.checkedAt > forecast.checkedAt;
}

function recordIsStale(record, now) {
  return Boolean(record?.data && (record.issue || record.data.freshness.status === "stale" ||
    record.data.freshness.source_status === "unavailable" || now - record.checkedAt >= 45 * MINUTE));
}

function shortDate(date) {
  return `${date.slice(8, 10)}.${date.slice(5, 7)}`;
}

const DISCIPLINE_NAMES = new Map([
  ["основы финансовой грамотности", "основы фин. грамотности"],
  ["системное программирование", "сист. прогр."],
  ["подготовка и тестирование", "под. и тест."],
  ["подготовка и тестирование программных модулей", "под. и тест."],
  ["поддержка и тестирование", "под. и тест."],
  ["поддержка и тестирование программных модулей", "под. и тест."],
]);

const DISCIPLINE_WORDS = new Map([
  ["английский", "англ."], ["архитектурное", "архит."], ["вычислительная", "вычисл."],
  ["государственное", "гос."], ["государственный", "гос."], ["дополнительное", "доп."],
  ["информационное", "информ."], ["информационные", "информ."], ["искусственный", "искусств."],
  ["конструирование", "конструир."], ["математическая", "матем."], ["машинное", "машин."],
  ["машинного", "машин."], ["многофункциональных", "многофункц."], ["моделирование", "моделир."],
  ["обеспечение", "обесп."], ["образовательные", "образов."], ["обучение", "обуч."],
  ["обучения", "обуч."], ["общественных", "обществ."], ["операционные", "операц."],
  ["практическая", "практ."], ["практическое", "практ."], ["прикладная", "прикл."],
  ["программирование", "прогр."], ["программное", "прогр."], ["программных", "прогр."],
  ["проектирование", "проект."], ["профессиональная", "проф."], ["профессиональной", "проф."],
  ["профессиональные", "проф."], ["психологическая", "психол."], ["разработка", "разраб."],
  ["строительные", "строит."], ["строительное", "строит."], ["технологические", "технол."],
  ["технология", "технол."], ["технологий", "технол."], ["техническая", "техн."],
  ["тестирование", "тест."], ["управление", "упр."], ["физическая", "физ."],
  ["финансовая", "фин."], ["финансовой", "фин."], ["экономическая", "экон."],
]);

const DISCIPLINE_CONNECTOR = /^(?:а|без|в|во|для|до|за|и|из|или|к|на|о|об|от|по|под|при|с|со|у|через|д\/о)$/iu;

function disciplineCase(source, short) {
  if (source === source.toUpperCase()) return short.toUpperCase();
  return /^[\p{Lu}]/u.test(source) ? short[0].toUpperCase() + short.slice(1) : short;
}

function abbreviateDiscipline(title) {
  const known = DISCIPLINE_NAMES.get(title.toLowerCase());
  if (known) return disciplineCase(title, known);
  return title.replace(/(?<![\p{L}.])[\p{L}]+(?![\p{L}.])/gu, word => {
    const short = DISCIPLINE_WORDS.get(word.toLowerCase());
    return short ? disciplineCase(word, short) : word;
  });
}

function fitDisciplineWords(title, budget) {
  if (title.length <= budget) return title;
  const words = title.split(" ");
  const prefix = [];
  let width = 0;
  for (const word of words) {
    if (width + word.length + (prefix.length ? 1 : 0) > budget) break;
    width += word.length + (prefix.length ? 1 : 0);
    prefix.push(word);
  }
  while (DISCIPLINE_CONNECTOR.test(prefix.at(-1) || "")) prefix.pop();
  return prefix.join(" ") || words.find(word => !DISCIPLINE_CONNECTOR.test(word)) || words[0];
}

function shortenDiscipline(value, budget) {
  const title = value.trim().replace(/\s+/gu, " ");
  const known = DISCIPLINE_NAMES.get(title.toLowerCase());
  if (known) return fitDisciplineWords(disciplineCase(title, known), budget);
  if (title.length <= budget) return title;

  const parts = title.split(" / ").map(abbreviateDiscipline);
  const abbreviated = parts.join(" / ");
  if (abbreviated.length <= budget) return abbreviated;

  const visible = Math.min(parts.length, Math.max(1, Math.floor((budget + 3) / 10)));
  const hidden = parts.length > visible ? ` +${parts.length - visible}` : "";
  const ordered = parts.slice(0, visible).map((part, index) => ({ part, index }))
    .sort((left, right) => left.part.length - right.part.length);
  let remaining = budget - 3 * (visible - 1) - hidden.length;
  const shortened = [];
  for (const [position, { part, index }] of ordered.entries()) {
    const item = fitDisciplineWords(part, Math.floor(remaining / (visible - position)));
    shortened[index] = item;
    remaining -= item.length;
  }
  return shortened.join(" / ") + hidden;
}

function lessonRow(lesson, now, timezone, budget) {
  const time = value => value === null ? "" : timeAt(instant(value), timezone);
  const distinctDetails = [...new Set(lesson.segments.map(segment =>
    [segment.room && `Ауд. ${segment.room}`, segment.teacher].filter(Boolean).join(" · ")).filter(Boolean))];
  const discipline = lesson.discipline.trim() || "Дисциплина уточняется";
  return {
    date: lesson.date,
    label: lesson.label || (lesson.number === null ? "Занятие" : `${lesson.number} пара`),
    discipline, shortDiscipline: shortenDiscipline(discipline, budget), room: lesson.room || "", teacher: lesson.teacher || "",
    start: time(lesson.start_at), end: Number.isFinite(lessonEnd(lesson)) ? time(lesson.end_at) : "",
    state: lessonState(lesson, now), replacement: lesson.replacement || "",
    dateLabel: shortDate(lesson.date), detail: distinctDetails.length > 1 ? distinctDetails.join(" / ") : "",
  };
}

function visibleLessons(lessons, focus, limit) {
  if (limit <= 0) return [];
  const index = lessons.indexOf(focus);
  const offset = index < limit ? 0 : Math.min(index - 1, lessons.length - limit);
  return lessons.slice(offset, offset + limit);
}

// The renderer uses these same heights for its fixed rows and section headers.
const MEDIUM_LAYOUT = { padding: 8, header: 24, headerGap: 3, row: 15, footerGap: 1, footer: 14 };
const LARGE_LAYOUT = { padding: 12, header: 23, status: 15, sectionGap: 5, section: 19, row: 17, detailedRow: 26, footerGap: 3, footer: 30 };

// iPhone sizes in points from https://developer.apple.com/design/human-interface-guidelines/widgets#iOS-dimensions
// In each entry: screen width, screen height, Medium height, Large height.
const IPHONE_WIDGET_HEIGHTS = [
  [430, 932, 170, 382], [428, 926, 170, 382], [414, 896, 169, 379], [414, 736, 157, 357],
  [393, 852, 158, 354], [390, 844, 158, 354], [375, 812, 155, 345], [375, 667, 148, 324],
  [360, 780, 155, 345], [320, 568, 141, 311],
];

function homeWidgetHeight(family, screen) {
  const column = family === "medium" ? 2 : 3;
  if (!screen) return family === "medium" ? 148 : 324;
  const width = Math.round(Math.min(screen.width, screen.height));
  const height = Math.round(Math.max(screen.width, screen.height));
  const exact = IPHONE_WIDGET_HEIGHTS.find(size => size[0] === width && size[1] === height);
  if (exact) return exact[column];
  const supported = IPHONE_WIDGET_HEIGHTS.filter(size => size[0] <= width && size[1] <= height);
  return supported.length ? Math.max(...supported.map(size => size[column])) : IPHONE_WIDGET_HEIGHTS.at(-1)[column];
}

function mediumCanShowTomorrow(lessons, now) {
  return lessons.every(lesson => lessonState(lesson, now) === "finished");
}

function lessonCountLabel(lessons) {
  const pairs = lessons.filter(lesson => lesson.number !== null).length;
  const count = pairs || lessons.length;
  const words = pairs || !count ? ["пара", "пары", "пар"] : ["занятие", "занятия", "занятий"];
  const form = count % 100 >= 11 && count % 100 <= 14 ? 2 : count % 10 === 1 ? 0 : count % 10 >= 2 && count % 10 <= 4 ? 1 : 2;
  return `${count} ${words[form]}`;
}

function largeWidgetRows({ lessons, following, focus, height, status, makeRow }) {
  const layout = LARGE_LAYOUT;
  const sections = following ? [lessons, following] : [lessons];
  const free = height - 2 * layout.padding - layout.header - (status ? layout.status : 0) -
    sections.length * (layout.sectionGap + layout.section) - layout.footerGap - layout.footer -
    sections.filter(items => !items.length).length * layout.row;
  const capacity = Math.max(0, Math.floor(free / layout.row));
  const followingCount = following && capacity > 1 ? Math.min(following.length, Math.max(capacity - lessons.length, Math.floor(capacity / 3))) : 0;
  const rows = visibleLessons(lessons, focus, capacity - followingCount).map(makeRow);
  const tomorrowRows = (following || []).slice(0, followingCount).map(makeRow);
  const detailCapacity = Math.max(0, Math.floor((free - (rows.length + tomorrowRows.length) * layout.row) / (layout.detailedRow - layout.row)));
  const details = [...rows, ...tomorrowRows].filter(row => row.teacher || row.detail || row.replacement);
  // Expand the active lesson and the nearest upcoming lesson before filling the rest in display order.
  const currentDetail = details.find(row => row.state === "current");
  const nextDetail = details.find(row => row.state === "upcoming");
  const detailed = new Set([...new Set([currentDetail, nextDetail, ...details].filter(Boolean))].slice(0, detailCapacity));
  for (const row of [...rows, ...tomorrowRows]) row.detailed = detailed.has(row);
  return { rows, tomorrowRows, hidden: lessons.length - rows.length, tomorrowHidden: (following?.length || 0) - tomorrowRows.length };
}

const ISSUE_LABELS = {
  offline: ["Нет интернета", "Нет сети"], api: ["API недоступен", "Сбой API"], group: ["Группа не найдена", "Нет группы"],
  setup: ["Откройте скрипт для настройки", "Настройка"], parameter: ["Проверьте параметр виджета", "Параметр"],
};

function buildViewModel({ family, settings, today = null, tomorrow = null, next = null, alternative = null, now, issue = null,
  height = homeWidgetHeight(family) }) {
  const timezone = settings.timezone || DEFAULTS.timezone;
  const todayDate = dateAt(now, timezone);
  const tomorrowDate = shiftDate(todayDate, 1);
  const tomorrowMode = settings.mode === "tomorrow";
  const auto = !tomorrowMode && settings.mode !== "today";
  const todayDay = today?.data?.date === todayDate ? today.data : null;
  const followingDay = tomorrow?.data?.date === tomorrowDate ? tomorrow.data : null;
  const todayLessons = selectLessons(todayDay?.lessons || [], settings.subgroup);
  const tomorrowLessons = selectLessons(followingDay?.lessons || [], settings.subgroup);
  const displayTomorrow = tomorrowMode || (family === "medium" && auto && todayDay && tomorrowLessons.length > 0 &&
    mediumCanShowTomorrow(todayLessons, now));
  const displayDate = displayTomorrow ? tomorrowDate : todayDate;
  const primary = displayTomorrow ? tomorrow : today;
  const mainDay = displayTomorrow ? followingDay : todayDay;
  const lessons = displayTomorrow ? tomorrowLessons : todayLessons;
  const current = lessons.find(lesson => lessonState(lesson, now) === "current");
  const unknown = lessons.find(lesson => lessonState(lesson, now) === "unknown");
  const localNext = upcomingLessons(lessons, now)[0];
  const dayFinished = lessons.length > 0 && !current && !localNext && !unknown;
  const forecastStillApplies = (lesson, record) => lesson &&
    (!followingDay || lesson.date !== tomorrowDate || !datedResponseIsNewer(tomorrow, record));
  const candidate = next?.data?.date === todayDate && next.data.next ? selectLessons([next.data.next], settings.subgroup)[0] : null;
  const remoteNext = forecastStillApplies(candidate, next) ? candidate : null;
  const alternativeNext = forecastStillApplies(alternative?.lesson, alternative?.record) ? alternative.lesson : null;
  const alternativeCurrent = !mainDay && alternativeNext?.date === todayDate && lessonState(alternativeNext, now) === "current" ? alternativeNext : null;
  const future = auto && !displayTomorrow ? upcomingLessons([...tomorrowLessons, ...[remoteNext, alternativeNext].filter(Boolean)], now)[0] : null;
  const nearest = localNext || future;
  const compact = family === "small" || family.startsWith("accessory");
  const focusLesson = current || localNext || (compact ? alternativeCurrent || future || unknown : unknown);
  const budget = family === "accessoryInline" ? 22 : family === "accessoryRectangular" ? 44 : family === "small" ? 31 : 33;
  const makeRow = lesson => lessonRow(lesson, now, timezone, budget);
  const focus = focusLesson ? makeRow(focusLesson) : null;
  const hasTomorrow = family === "large" && !tomorrowMode && !issue;
  const nextRecord = nearest === remoteNext ? next : nearest && nearest === alternativeNext ? alternative.record : tomorrow;
  const displayRecord = compact && focusLesson && !lessons.includes(focusLesson) ?
    (focusLesson === alternativeCurrent ? alternative.record : nextRecord) : mainDay ? primary : null;
  const displayed = [displayRecord, ...(hasTomorrow && followingDay ? [tomorrow] : []),
    ...(future && nearest === future ? [nextRecord] : [])].filter(record => record?.data);
  const sourceFailed = displayed.some(record => record.data.freshness.source_status === "unavailable");
  const stale = displayed.some(record => recordIsStale(record, now));
  const sourceUnknown = displayed.some(record => record.data.freshness.status === "unknown");
  const checkedAt = displayRecord?.data && displayRecord.checkedAt;
  const secondaryIssue = hasTomorrow || family === "medium" ? (displayTomorrow ? today?.issue : tomorrow?.issue) : null;
  const resolvedIssue = issue || primary?.issue || displayRecord?.issue || secondaryIssue || (auto && !displayTomorrow && next?.issue);
  const [issueLabel, issueShortLabel] = ISSUE_LABELS[resolvedIssue] || ["", ""];
  const dateText = displayTomorrow ? "Завтра" : "Сегодня";
  let stateLabel;
  if (resolvedIssue === "setup") stateLabel = "Виджет не настроен";
  else if (resolvedIssue === "parameter") stateLabel = "Ошибка настройки виджета";
  else if (current || compact && alternativeCurrent) stateLabel = "Пара идёт";
  else if (localNext || compact && !mainDay && future) stateLabel = displayTomorrow ? "Первая пара завтра" : "Следующая пара";
  else if (!mainDay) stateLabel = "Расписание недоступно";
  else if (mainDay.status === "not_published") stateLabel = "Расписание не опубликовано";
  else if (!lessons.length) stateLabel = `${dateText} нет занятий`;
  else if (unknown) stateLabel = "Время уточняется";
  else stateLabel = "Все пары закончились";
  const forecastTomorrow = auto && [remoteNext, alternativeNext].some(lesson => lesson?.date === tomorrowDate);
  let tomorrowMessage = "";
  if (!tomorrowLessons.length) {
    if (forecastTomorrow) tomorrowMessage = "Полный список недоступен";
    else if (!followingDay) tomorrowMessage = "Нет данных";
    else if (today?.issue || recordIsStale(tomorrow, now) || followingDay.freshness.status === "unknown") {
      tomorrowMessage = "Не удалось проверить";
    } else {
      tomorrowMessage = followingDay.status === "not_published" ? "Не опубликовано" : "Нет занятий";
    }
  }
  const nextLabel = nearest ? ["Далее", nearest.date !== displayDate && shortDate(nearest.date),
    timeAt(instant(nearest.start_at), timezone), nearest.discipline].filter(Boolean).join(" · ") : "";
  const relativeFocus = focus?.state === "current" ? "Сейчас" : focus?.date === todayDate ? "Сегодня" : focus?.date === tomorrowDate ? "Завтра" : "";
  const focusLabel = focus ? (relativeFocus ? `${relativeFocus} · ${focus.label}` : "Следующая пара").toUpperCase() : "";
  const statusLabel = [current ? `Сейчас · ${current.label}` : "", nearest ? ["Далее", nearest.date !== displayDate && shortDate(nearest.date),
    current && nearest.label, timeAt(instant(nearest.start_at), timezone), !current && shortenDiscipline(nearest.discipline, 32)]
    .filter(Boolean).join(" · ") : ""]
    .filter(Boolean).join("  /  ");
  let rows = [];
  let tomorrowRows = [];
  let hidden = 0;
  let tomorrowHidden = 0;
  let mediumHint = "";
  if (family === "medium") {
    const layout = MEDIUM_LAYOUT;
    if (!displayTomorrow && future && !current && !localNext && !unknown) mediumHint = statusLabel;
    const free = height - (2 * layout.padding + layout.header + layout.headerGap + layout.footerGap + layout.footer) -
      (mediumHint ? layout.row : 0);
    const capacity = Math.max(0, Math.floor(free / layout.row));
    rows = visibleLessons(lessons, current || localNext, capacity).map(makeRow);
    hidden = lessons.length - rows.length;
  } else if (family === "large") {
    ({ rows, tomorrowRows, hidden, tomorrowHidden } = largeWidgetRows({ lessons, following: hasTomorrow ? tomorrowLessons : null,
      focus: current || localNext, height, status: statusLabel, makeRow }));
  }
  const boundaries = [midnightAfter(now, timezone), ...[...todayLessons, ...tomorrowLessons, ...[nearest, alternativeCurrent].filter(Boolean)]
    .flatMap(lesson => [instant(lesson.start_at), lessonEnd(lesson)]).filter(value => value > now)];
  boundaries.push(primary?.retryAt > now ? primary.retryAt : now + CHECK_INTERVAL);
  const group = mainDay?.group.name || settings.group || "";
  return {
    family, group: group + (group && settings.subgroup ? ` · ${settings.subgroup}` : ""),
    dateLabel: shortDate(displayDate), title: dateText, stateLabel, statusLabel, mediumHint, issueLabel, issueShortLabel, focusLabel,
    updatedLabel: checkedAt ? `Проверено ${shortDate(dateAt(checkedAt, timezone))} ${timeAt(checkedAt, timezone)}` : "",
    sourceLabel: sourceFailed ? "Источник недоступен" : stale ? "Данные устарели" : sourceUnknown ? "Актуальность неизвестна" : "",
    sourceShortLabel: sourceFailed ? "Сбой источника" : stale ? "Устарело" : sourceUnknown ? "Не проверено" : "",
    freshnessLabel: issueShortLabel || (sourceFailed ? "Сбой источника" : stale ? "Устарело" : sourceUnknown ? "Не проверено" :
      displayed.length ? "Актуально" : "Данных нет"),
    countLabel: lessonCountLabel(lessons), dayFinished, focus, rows, hidden,
    tomorrowLabel: hasTomorrow ? `Завтра · ${tomorrowMessage || shortDate(tomorrowDate)}` : "",
    tomorrowMessage,
    tomorrowRows, tomorrowHidden, tomorrowDateLabel: hasTomorrow ? shortDate(tomorrowDate) : "",
    nextLabel, refreshAt: new Date(Math.max(now + MINUTE, Math.min(...boundaries))),
  };
}

function mondayOf(date) {
  return shiftDate(date, -((new Date(`${date}T00:00:00Z`).getUTCDay() + 6) % 7));
}

function validateWeek(data, group, monday) {
  return isGroup(data?.group) && data.group.id === group && isTimezone(data.timezone) && isFreshness(data.freshness) &&
    data.week_start === monday && data.week_end === shiftDate(monday, 6) && Array.isArray(data.days) && data.days.length === 7 &&
    data.days.every((day, index) => validateDay({ ...day, group: data.group, timezone: data.timezone, freshness: data.freshness },
      group, shiftDate(monday, index)));
}

async function loadSchedule({ family, settings, cache, request, now, force = false }) {
  let timezone = settings.timezone || DEFAULTS.timezone;
  let todayDate = dateAt(now, timezone);
  const group = settings.group;
  const groupQuery = `group=${encodeURIComponent(group)}`;
  const prefix = `${settings.apiBase}/api/v1/schedule`;
  const resource = (url, date, validate, cacheOnly, revalidate = false) => loadResource({ url, key: [url, group, settings.subgroup, date],
    validate, request, cache, now, force: force || revalidate, cacheOnly });
  const day = (date, cacheOnly = false, revalidate = false) => resource(`${prefix}?${groupQuery}&date=${date}`, date,
    data => validateDay(data, group, date), cacheOnly, revalidate);
  const tomorrowMode = settings.mode === "tomorrow";
  const selectedDate = () => tomorrowMode ? shiftDate(todayDate, 1) : todayDate;
  let primary = await day(selectedDate());
  if (primary?.data?.timezone && primary.data.timezone !== timezone) {
    const requestedDate = selectedDate();
    timezone = primary.data.timezone;
    todayDate = dateAt(now, timezone);
    if (selectedDate() !== requestedDate) primary = await day(selectedDate());
  }
  const updatedSettings = { ...settings, timezone };
  if (tomorrowMode) return { settings: updatedSettings, tomorrow: primary };

  const tomorrowDate = shiftDate(todayDate, 1);
  const blocked = !!primary?.issue;
  const todayLessons = selectLessons(primary?.data?.lessons || [], settings.subgroup);
  const mediumTomorrow = family === "medium" && settings.mode !== "today" && primary?.data && mediumCanShowTomorrow(todayLessons, now);
  let tomorrow = family === "large" || mediumTomorrow ? await day(tomorrowDate, blocked) : null;
  const tomorrowLessons = selectLessons(tomorrow?.data?.lessons || [], settings.subgroup);
  if (mediumTomorrow && tomorrowLessons.length) return { settings: updatedSettings, today: primary, tomorrow };
  if (settings.mode === "today" || upcomingLessons(todayLessons, now).length) {
    return { settings: updatedSettings, today: primary, tomorrow };
  }
  const upcomingTomorrow = upcomingLessons(tomorrowLessons, now);
  if (upcomingTomorrow.length && upcomingTomorrow[0].date === tomorrowDate && !settings.subgroup &&
      !todayLessons.some(lesson => lessonState(lesson, now) === "unknown")) {
    return { settings: updatedSettings, today: primary, tomorrow };
  }
  const next = await resource(`${prefix}/next?${groupQuery}`, todayDate, data => validateNext(data, group, todayDate),
    blocked || !!tomorrow?.issue);
  const candidate = next?.data?.next;
  if (blocked && !tomorrow) tomorrow = await day(tomorrowDate, true);
  if (!blocked && !next?.issue && tomorrow?.data && !tomorrow.issue && !tomorrowLessons.length && candidate?.date === tomorrowDate &&
      tomorrow.checkedAt < next.checkedAt && selectLessons([candidate], settings.subgroup).length && !datedResponseIsNewer(tomorrow, next)) {
    // A forecast can see a new publication before the separately cached day expires.
    tomorrow = await day(tomorrowDate, false, true);
  }

  let alternative;
  if (settings.subgroup && candidate && !selectLessons([candidate], settings.subgroup).length) {
    // The API only searches by group. Inspect the published week or the exact next date once.
    const monday = mondayOf(todayDate);
    const cacheOnly = blocked || !!next.issue;
    const sameWeek = candidate.date <= shiftDate(monday, 6);
    const record = sameWeek ? await resource(`${prefix}/week?${groupQuery}`, monday,
      data => validateWeek(data, group, monday), cacheOnly) : await day(candidate.date, cacheOnly);
    const days = sameWeek ? record?.data?.days || [] : [record?.data];
    const lessons = days.filter(value => value?.date >= todayDate).flatMap(value => value.lessons);
    const lesson = upcomingLessons(selectLessons(lessons, settings.subgroup), now)[0];
    if (lesson) alternative = { lesson, record };
  }
  if (!primary?.data && !next?.data && ["offline", "api"].includes(primary?.issue)) {
    // A previous /next response can still describe a lesson on the correct date after midnight.
    const url = `${prefix}/next?${groupQuery}`;
    for (let daysAgo = 1; daysAgo <= RETENTION / DAY; daysAgo++) {
      const cachedDate = shiftDate(todayDate, -daysAgo);
      const record = cache.get([url, group, settings.subgroup, cachedDate], data => validateNext(data, group, cachedDate), now);
      if (!record?.data) continue;
      const lesson = record.data.next && selectLessons([record.data.next], settings.subgroup)[0];
      if (lesson && lesson.date >= todayDate && ["current", "upcoming"].includes(lessonState(lesson, now))) alternative = { lesson, record };
      break;
    }
  }
  return { settings: updatedSettings, today: primary, tomorrow, next, alternative };
}

async function scriptableRequest(url, headers) {
  const request = new Request(url);
  request.headers = headers;
  request.timeoutInterval = 5;
  // Keep the configured origin and HTTPS transport explicit for every request.
  request.onRedirect = () => null;
  let body;
  try {
    body = await request.loadString();
  } catch (error) {
    if (!request.response?.statusCode || request.response.statusCode === 200) throw error;
  }
  return { body, status: request.response.statusCode, headers: request.response.headers };
}

function localSettings(files, folder) {
  const path = files.joinPath(folder, "settings-v1.json");
  try {
    if (!files.fileExists(path) || files.fileSize(path) > MAX_SETTINGS_KB) return { ...DEFAULTS };
    const saved = JSON.parse(files.readString(path));
    const apiBase = normalizeBase(saved.apiBase);
    if (!apiBase || typeof saved.group !== "string" || !saved.group.trim() || saved.group.length > 128 ||
        typeof saved.subgroup !== "string" || saved.subgroup.length > 64 || !isTimezone(saved.timezone)) return { ...DEFAULTS };
    return { apiBase, group: saved.group, subgroup: saved.subgroup, timezone: saved.timezone,
      mode: MODES.includes(saved.mode) ? saved.mode : DEFAULTS.mode, theme: THEMES.includes(saved.theme) ? saved.theme : DEFAULTS.theme,
      telegramUrl: normalizeTelegram(saved.telegramUrl) };
  } catch {
    return { ...DEFAULTS };
  }
}

async function optionsAlert(title, message, options) {
  const alert = new Alert();
  alert.title = title;
  alert.message = message;
  for (const option of options) alert.addAction(option);
  alert.addCancelAction("Отмена");
  return await alert.presentAlert();
}

async function tell(title, message) {
  const alert = new Alert();
  alert.title = title;
  alert.message = message;
  alert.addAction("OK");
  await alert.presentAlert();
}

function parseVersion(version) {
  if (typeof version !== "string" || !/^(?:0|[1-9]\d{0,5})(?:\.(?:0|[1-9]\d{0,5})){2}$/.test(version)) return null;
  return version.split(".").map(Number);
}

function compareVersions(left, right) {
  for (let i = 0; i < 3; i++) {
    if (left[i] !== right[i]) return left[i] - right[i];
  }
  return 0;
}

function latestWidgetRelease(releases, minimumVersion = parseVersion(SCRIPT_VERSION)) {
  if (!Array.isArray(releases)) throw new Error("GitHub вернул неверный список выпусков.");
  let latest;
  for (const release of releases) {
    const version = typeof release?.tag_name === "string" && release.tag_name.startsWith("scriptable-v") ? release.tag_name.slice(12) : "";
    const parts = parseVersion(version);
    const minimum = latest?.parts ?? minimumVersion;
    if (release?.draft !== false || release.prerelease !== false || !parts || minimum && compareVersions(parts, minimum) <= 0) continue;
    latest = { release, version, parts };
  }
  if (!latest) return null;

  const { release, version } = latest;
  const url = `https://github.com/${UPDATE_REPO}/releases/download/${release.tag_name}/${UPDATE_ASSET}`;
  const asset = Array.isArray(release.assets) && release.assets.find(item => item?.name === UPDATE_ASSET);
  if (!asset || asset.state !== "uploaded" || asset.browser_download_url !== url ||
      !Number.isSafeInteger(asset.size) || asset.size <= 0 || asset.size > MAX_UPDATE_BYTES ||
      typeof asset.digest !== "string" || !/^sha256:[a-f0-9]{64}$/.test(asset.digest)) {
    throw new Error("В выпуске нет проверяемого файла скрипта.");
  }
  const notes = typeof release.body === "string" ? release.body.trim() : "";
  return { version, url, size: asset.size, hash: asset.digest.slice(7), notes: notes.length > 420 ? `${notes.slice(0, 420)}…` : notes };
}

// SHA-256 over the exact bounded bytes returned by Scriptable's Data API.
function sha256(bytes) {
  const constants = [
    0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4, 0xab1c5ed5,
    0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe, 0x9bdc06a7, 0xc19bf174,
    0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc, 0x2de92c6f, 0x4a7484aa, 0x5cb0a9dc, 0x76f988da,
    0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7, 0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967,
    0x27b70a85, 0x2e1b2138, 0x4d2c6dfc, 0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85,
    0xa2bfe8a1, 0xa81a664b, 0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070,
    0x19a4c116, 0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3,
    0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7, 0xc67178f2,
  ];
  const hash = new Uint32Array([0x6a09e667, 0xbb67ae85, 0x3c6ef372, 0xa54ff53a, 0x510e527f, 0x9b05688c, 0x1f83d9ab, 0x5be0cd19]);
  const padded = new Uint8Array(Math.ceil((bytes.length + 9) / 64) * 64);
  padded.set(bytes);
  padded[bytes.length] = 0x80;
  const view = new DataView(padded.buffer);
  view.setUint32(padded.length - 4, bytes.length * 8);
  const words = new Uint32Array(64);
  const rotate = (word, n) => (word >>> n) | (word << (32 - n));

  for (let start = 0; start < padded.length; start += 64) {
    for (let i = 0; i < 16; i++) words[i] = view.getUint32(start + 4 * i);
    for (let i = 16; i < 64; i++) {
      const x = words[i - 15];
      const y = words[i - 2];
      words[i] = words[i - 16] + (rotate(x, 7) ^ rotate(x, 18) ^ (x >>> 3)) + words[i - 7] + (rotate(y, 17) ^ rotate(y, 19) ^ (y >>> 10));
    }
    let [a, b, c, d, e, f, g, h] = hash;
    for (let i = 0; i < 64; i++) {
      const sum1 = rotate(e, 6) ^ rotate(e, 11) ^ rotate(e, 25);
      const choice = (e & f) ^ (~e & g);
      const temp1 = h + sum1 + choice + constants[i] + words[i];
      const sum0 = rotate(a, 2) ^ rotate(a, 13) ^ rotate(a, 22);
      const majority = (a & b) ^ (a & c) ^ (b & c);
      h = g;
      g = f;
      f = e;
      e = (d + temp1) >>> 0;
      d = c;
      c = b;
      b = a;
      a = (temp1 + sum0 + majority) >>> 0;
    }
    [a, b, c, d, e, f, g, h].forEach((word, i) => { hash[i] += word; });
  }
  return Array.from(hash, word => word.toString(16).padStart(8, "0")).join("");
}

function assetHost(url) {
  return typeof url === "string" && /^https:\/\/(?:release-assets|objects)\.githubusercontent\.com\//.test(url);
}

async function githubUpdateRequest(url, { asset = false, timeout = 10 } = {}) {
  const request = new Request(url);
  request.headers = { Accept: asset ? "application/octet-stream" : "application/vnd.github+json" };
  request.timeoutInterval = timeout;
  request.onRedirect = destination => asset && assetHost(destination.url) ? destination : null;
  let result;
  try {
    result = asset ? await request.load() : await request.loadString();
  } catch {
    throw new Error("Проверьте подключение к GitHub и попробуйте снова.");
  }
  const response = request.response;
  if (response?.statusCode !== 200 || (response.url !== url && !(asset && assetHost(response.url)))) {
    throw new Error("GitHub не смог отдать обновление. Попробуйте позже.");
  }
  return result;
}

async function fetchWidgetReleases(timeout) {
  return responseJson(await githubUpdateRequest(UPDATE_INDEX, { timeout }));
}

function saveWidgetUpdate(cache, now, update) {
  cache.set(UPDATE_CACHE_KEY, { data: { version: update?.version ?? null }, checkedAt: now,
    etag: null, retryAt: 0, issue: null }, now);
}

function isWidgetUpdateAvailable(version) {
  const parts = parseVersion(version);
  return parts !== null && compareVersions(parts, parseVersion(SCRIPT_VERSION)) > 0;
}

async function hasWidgetUpdate(cache, now) {
  const saved = cache.get(UPDATE_CACHE_KEY, data => data?.version === null || parseVersion(data?.version) !== null, now);
  if (!saved || (saved.retryAt <= now && now - saved.checkedAt >= DAY)) {
    // Mark the next check before contacting GitHub so other widgets can share it.
    cache.set(UPDATE_CACHE_KEY, { data: saved?.data ?? null, checkedAt: saved?.checkedAt ?? 0,
      etag: null, retryAt: now + DAY, issue: "api" }, now);
    try {
      const update = latestWidgetRelease(await fetchWidgetReleases(3), null);
      saveWidgetUpdate(cache, now, update);
      return isWidgetUpdateAvailable(update?.version);
    } catch {
      // A GitHub failure should only affect the update hint.
    }
  }
  return isWidgetUpdateAvailable(saved?.data?.version);
}

function widgetUpdateLink() {
  const script = URLScheme.forRunningScript();
  return `${script}${script.includes("?") ? "&" : "?"}${UPDATE_LINK_PARAMETER}=1`;
}

function installedVersion(source) {
  const header = source?.slice(0, 1024);
  // Scriptable may prepend its own icon and editor metadata when saving a file.
  return /^const SCRIPT_VERSION = "([\d.]+)";\r?$/m.exec(header || "")?.[1];
}

function scriptStorage(local, path) {
  if (typeof path !== "string" || !path.startsWith("/") || !path.endsWith(".js") || path.endsWith(BACKUP_SUFFIX) || path.split("/").includes("..")) return null;
  const normalized = value => value.replace(/^\/private(?=\/var\/)/, "").replace(/\/+$/, "");
  const inDocuments = files => normalized(path).startsWith(`${normalized(files.documentsDirectory())}/`);
  if (inDocuments(local)) return local;
  try {
    const cloud = FileManager.iCloud();
    if (inDocuments(cloud)) return cloud;
  } catch {
    // FileManager.iCloud() is unavailable when iCloud Drive is disabled.
  }
  return null;
}

function readUpdateScript(files, path) {
  try {
    return files.readString(path);
  } catch {
    return null;
  }
}

function writeUpdateScript(files, path, source) {
  try {
    files.writeString(path, source);
    return readUpdateScript(files, path) === source;
  } catch {
    return false;
  }
}

function installWidgetUpdate(files, path, data, update) {
  const bytes = data?.getBytes();
  const source = data?.toRawString("UTF-8");
  if (bytes?.length !== update.size || sha256(bytes) !== update.hash || installedVersion(source) !== update.version) {
    throw new Error("Файл выпуска не прошёл проверку размера, контрольной суммы или версии.");
  }
  const original = readUpdateScript(files, path);
  if (installedVersion(original) !== SCRIPT_VERSION) throw new Error("Файл скрипта изменился. Запустите его ещё раз.");
  const backup = `${path.slice(0, -3)}${BACKUP_SUFFIX}`;
  if (!writeUpdateScript(files, backup, original)) throw new Error("Не удалось сохранить резервную копию.");
  if (writeUpdateScript(files, path, source)) return;
  if (readUpdateScript(files, path) !== original) writeUpdateScript(files, path, original);
  throw new Error("Не удалось заменить файл. Предыдущий код сохранён в резервной копии.");
}

async function checkWidgetUpdate(local, path, cache) {
  try {
    const releases = await fetchWidgetReleases();
    const update = latestWidgetRelease(releases);
    if (!update) {
      try {
        saveWidgetUpdate(cache, Date.now(), latestWidgetRelease(releases, null));
      } catch {
        // The interactive check already established there are no newer releases.
      }
      return await tell("Обновлений нет", `Установлена версия ${SCRIPT_VERSION}.`);
    }
    saveWidgetUpdate(cache, Date.now(), update);
    const files = scriptStorage(local, path);
    if (!files) return await tell("Откройте основной скрипт", "Запустите установленный скрипт расписания из библиотеки Scriptable.");
    const description = [`Установлена версия ${SCRIPT_VERSION}.`, update.notes].filter(Boolean).join("\n\n");
    if (await optionsAlert(`Доступна версия ${update.version}`, description, ["Установить"]) !== 0) return;
    const data = await githubUpdateRequest(update.url, { asset: true });
    installWidgetUpdate(files, path, data, update);
    await tell("Скрипт обновлён", `Версия ${update.version} установлена. Запустите скрипт ещё раз. Настройки виджета сохранены.`);
  } catch (error) {
    const message = error instanceof Error ? error.message : "Попробуйте ещё раз в Scriptable.";
    await tell("Не удалось обновить скрипт", message);
  }
}

async function chooseGroup(groups) {
  const table = new UITable();
  const header = new UITableRow();
  header.isHeader = true;
  header.addText("Учебная группа");
  table.addRow(header);
  let selected;
  for (const group of [...groups].sort((left, right) => left.name.localeCompare(right.name, "ru", { numeric: true }))) {
    const row = new UITableRow();
    row.addText(group.name);
    row.dismissOnSelect = true;
    row.onSelect = () => { selected = group.id; };
    table.addRow(row);
  }
  await table.present();
  return selected;
}

async function configure(settings, cache, files, folder) {
  const server = new Alert();
  server.title = "Адреса расписания";
  server.message = "Укажите HTTPS-адрес Schedule API и ссылку на вашего Telegram-бота.";
  server.addTextField("https://schedule.example.org", settings.apiBase);
  server.addTextField("https://t.me/имя_бота", settings.telegramUrl);
  server.addAction("Далее");
  server.addCancelAction("Отмена");
  if (await server.presentAlert() < 0) return;
  const apiBase = normalizeBase(server.textFieldValue(0));
  const telegramInput = server.textFieldValue(1).trim();
  const telegramUrl = normalizeTelegram(telegramInput);
  if (!apiBase || telegramInput && !telegramUrl) return await tell("Проверьте адреса", "Нужен HTTPS-адрес API без параметров и ссылка вида https://t.me/имя_бота.");
  const url = `${apiBase}/api/v1/groups`;
  const groups = await loadResource({ url, key: [url], validate: validateGroups, request: scriptableRequest, cache, now: Date.now() });
  if (!groups?.data) return await tell("Список групп недоступен", ISSUE_LABELS[groups?.issue || "api"][0]);
  if (!groups.data.groups.length) return await tell("Список групп пуст", "Группы появятся после публикации расписания корпуса 1.");
  const group = await chooseGroup(groups.data.groups);
  if (!group) return;
  const subgroupAlert = new Alert();
  subgroupAlert.title = "Подгруппа";
  subgroupAlert.message = "Пустое поле показывает расписание всей группы.";
  subgroupAlert.addTextField("Например, 1", group === settings.group ? settings.subgroup : "");
  subgroupAlert.addAction("Далее");
  subgroupAlert.addCancelAction("Отмена");
  if (await subgroupAlert.presentAlert() < 0) return;
  const subgroup = subgroupAlert.textFieldValue(0).trim();
  if (subgroup.length > 64) return await tell("Проверьте подгруппу", "Введите до 64 символов.");
  const mode = MODES[await optionsAlert("Какое расписание показывать?", "", ["Автоматически", "Сегодня", "Завтра"])];
  if (!mode) return;
  const theme = THEMES[await optionsAlert("Тема виджета", "", ["Как в системе", "Светлая", "Тёмная"])];
  if (!theme) return;
  if (!files.fileExists(folder)) files.createDirectory(folder, true);
  writeLocalJson(files, files.joinPath(folder, "settings-v1.json"), { apiBase, group, subgroup, timezone: groups.data.timezone, mode, theme, telegramUrl });
  await tell("Настройки сохранены", `Группа ${group}. Добавьте виджет Scriptable и выберите этот скрипт.`);
}

async function previewFamily() {
  const choice = await optionsAlert("Размер виджета", "", ["Маленький", "Средний", "Большой", "Прямоугольный · экран блокировки",
    "Круглый · экран блокировки", "Строка · экран блокировки"]);
  return FAMILIES[choice];
}

async function showPreview(model, settings) {
  if (!await presentWidget(renderWidget(model, settings), model.family)) {
    await tell("Размер недоступен", "В этой версии Scriptable нет предпросмотра выбранного виджета.");
  }
}

function scriptableWidgetHeight(family) {
  if (family !== "medium" && family !== "large") return undefined;
  if (typeof Device === "undefined") return homeWidgetHeight(family);
  if (Device.isPad?.()) return family === "medium" ? 120 : 260;
  return homeWidgetHeight(family, Device.screenSize());
}

async function runScriptable() {
  const files = FileManager.local();
  const folder = files.joinPath(files.documentsDirectory(), "schedule-ios-widget");
  const cache = makeCache(files, files.joinPath(folder, "cache-v1"));
  const updateCache = makeCache(files, files.joinPath(folder, "update-v1"));
  const saved = localSettings(files, folder);
  try {
    if (config.runsInWidget) {
      const family = FAMILIES.includes(config.widgetFamily) ? config.widgetFamily : "large";
      let settings = saved;
      let issue = null;
      try {
        settings = { ...saved, ...parseWidgetParameter(args.widgetParameter) };
      } catch {
        issue = "parameter";
      }
      if (!settings.apiBase || !settings.group) issue ||= "setup";
      const force = family === "large" && args.widgetAction?.id === SCHEDULE_CHECK_ACTION;
      const now = Date.now();
      const [schedule, updateAvailable] = await Promise.all([
        issue ? { settings } : loadSchedule({ family, settings, cache, request: scriptableRequest, now, force }),
        !issue && (family === "medium" || family === "large") ? hasWidgetUpdate(updateCache, now) : false,
      ]);
      const model = buildViewModel({ family, ...schedule, now: Date.now(), issue, height: scriptableWidgetHeight(family) });
      const widget = renderWidget(model, settings, { checkSchedule: !issue, updateUrl: updateAvailable ? widgetUpdateLink() : "" });
      if (issue || !settings.telegramUrl) widget.url = URLScheme.forRunningScript();
      Script.setWidget(widget);
      return;
    }

    const scriptPath = typeof module === "undefined" ? null : module.filename;
    if (args.queryParameters?.[UPDATE_LINK_PARAMETER] === "1") return await checkWidgetUpdate(files, scriptPath, updateCache);
    const action = await optionsAlert(`Расписание · ${SCRIPT_VERSION}`, saved.group ? `Учебная группа ${saved.group}` : "Виджет ещё не настроен.",
      ["Настроить", "Проверить расписание", "Проверить обновление"]);
    if (action === 0) return await configure(saved, cache, files, folder);
    if (action === 1) {
      if (!saved.apiBase || !saved.group) return await tell("Виджет не настроен", "Выберите «Настроить» при запуске скрипта.");
      const family = await previewFamily();
      if (!family) return;
      const schedule = await loadSchedule({ family, settings: saved, cache, request: scriptableRequest, now: Date.now(), force: true });
      return await showPreview(buildViewModel({ family, ...schedule, now: Date.now(), height: scriptableWidgetHeight(family) }), schedule.settings);
    }
    if (action === 2) return await checkWidgetUpdate(files, scriptPath, updateCache);
  } finally {
    Script.complete();
  }
}

// Native Scriptable layout. The view model supplies strings in college time.
const WIDGET_PREVIEW_METHODS = {
  small: "presentSmall",
  medium: "presentMedium",
  large: "presentLarge",
  accessoryCircular: "presentAccessoryCircular",
  accessoryInline: "presentAccessoryInline",
  accessoryRectangular: "presentAccessoryRectangular",
};

function widgetPalette(theme) {
  const color = (light, dark) => {
    if (theme === "light") return new Color(light);
    if (theme === "dark") return new Color(dark);
    return Color.dynamic(new Color(light), new Color(dark));
  };
  return {
    background: color("#F6F8FC", "#131923"),
    primary: color("#172238", "#F2F6FC"),
    secondary: color("#53637B", "#B1BED0"),
    finished: color("#627189", "#A0ADC0"),
    accent: color("#174CA2", "#A7C8FF"),
    selection: color("#E4EEFF", "#212F47"),
    success: color("#246854", "#9BDBC5"),
    warning: color("#82480F", "#FFD394"),
  };
}

function widgetText(parent, value, font, color, lines = 1) {
  const text = parent.addText(value.replace(/\s+/gu, " ").trim());
  text.font = font;
  if (color) text.textColor = color;
  text.lineLimit = lines;
  text.minimumScaleFactor = lines === 1 ? 0.86 : 1;
  return text;
}

function widgetHorizontal(parent, spacing = 0, height = 0) {
  const stack = parent.addStack();
  stack.layoutHorizontally();
  stack.centerAlignContent();
  stack.spacing = spacing;
  if (height) stack.size = new Size(0, height);
  return stack;
}

function widgetSymbol(parent, name, color, size) {
  const symbol = SFSymbol.named(name);
  if (!symbol) return;
  const image = parent.addImage(symbol.image);
  if (color) image.tintColor = color;
  image.imageSize = new Size(size, size);
}

function widgetJoin(...parts) {
  return parts.filter(Boolean).join(" · ");
}

function widgetRange(lesson) {
  if (lesson.start && lesson.end) return `${lesson.start}–${lesson.end}`;
  return lesson.start || (lesson.end ? `до ${lesson.end}` : "Время уточняется");
}

function widgetLessonColor(lesson, colors) {
  if (lesson.state === "current") return colors.accent;
  if (lesson.state === "finished") return colors.finished;
  return colors.primary;
}

function widgetDayFinished(model) {
  const focus = model.focus;
  return model.rows.length > 0 && model.rows.every((lesson) => lesson.state === "finished") &&
    (!focus || focus.state === "finished" || focus.dateLabel !== model.dateLabel);
}

function widgetColumn(parent, width) {
  const column = parent.addStack();
  column.size = new Size(width, 0);
  return column;
}

function widgetTitle(parent, title, trailing, colors, height, fontSize) {
  const header = widgetHorizontal(parent, 5, height);
  widgetText(header, title, Font.boldSystemFont(fontSize), colors.primary);
  header.addSpacer(null);
  if (trailing) widgetText(header, trailing, Font.mediumSystemFont(11), colors.secondary);
}

function widgetSlotLabel(lesson) {
  const numbered = /^(\d+)\s+пара$/iu.exec(lesson.label);
  if (numbered) return numbered[1];
  if (/^классный час$/iu.test(lesson.label)) return "Кл. ч.";
  return lesson.label;
}

function widgetAgendaRow(parent, lesson, colors, height, showRange = false) {
  const row = widgetHorizontal(parent, 5, height);
  row.setPadding(0, 4, 0, 4);
  const color = widgetLessonColor(lesson, colors);
  if (lesson.state === "current") {
    row.backgroundColor = colors.selection;
    row.cornerRadius = 5;
  }
  const slot = widgetColumn(row, 27);
  widgetText(slot, widgetSlotLabel(lesson), Font.semiboldSystemFont(11), color);
  const time = widgetColumn(row, showRange ? 70 : 39);
  const start = lesson.start || "—";
  widgetText(time, showRange && lesson.end ? widgetRange(lesson) : start, Font.regularMonospacedSystemFont(10), color);
  widgetText(row, showRange ? lesson.discipline : lesson.shortDiscipline, Font.mediumSystemFont(11), color);
  row.addSpacer(null);
  const room = widgetColumn(row, 54);
  room.addSpacer(null);
  widgetText(room, lesson.room || "—", Font.regularSystemFont(11), color);
}

function widgetDetailedLesson(parent, lesson, colors) {
  const row = widgetHorizontal(parent, 7, LARGE_LAYOUT.detailedRow);
  row.setPadding(0, 4, 0, 4);
  const color = widgetLessonColor(lesson, colors);
  if (lesson.state === "current") {
    row.backgroundColor = colors.selection;
    row.cornerRadius = 5;
  }
  const slot = widgetColumn(row, 74);
  slot.layoutVertically();
  widgetText(slot, lesson.label, Font.semiboldSystemFont(11), color);
  widgetText(slot, widgetRange(lesson), Font.regularMonospacedSystemFont(10), color);
  const body = row.addStack();
  body.layoutVertically();
  widgetText(body, lesson.discipline, Font.mediumSystemFont(11), color);
  const room = lesson.room ? "Ауд. " + lesson.room : "";
  const detail = widgetJoin(lesson.replacement, lesson.detail || widgetJoin(room, lesson.teacher));
  if (detail) widgetText(body, detail, Font.regularSystemFont(10), lesson.state === "finished" ? colors.finished : colors.secondary);
  row.addSpacer(null);
}

function widgetFooter(widget, model, colors, { height = 0, trailing = "", compact = false, checkSchedule = false, updateUrl = "" } = {}) {
  const warning = model.issueShortLabel || model.sourceShortLabel;
  const status = compact ? warning : model.freshnessLabel;
  const updated = compact && warning ? model.updatedLabel.replace(/^Проверено\s+/u, "") : model.updatedLabel;
  if (!status && !updated && !trailing && !updateUrl) return;
  widget.addSpacer(null);
  const footer = widgetHorizontal(widget, 4, height);
  if (status) {
    const color = warning ? colors.warning : status === "Актуально" ? colors.success : colors.secondary;
    widgetText(footer, compact ? status : "● " + status, Font.mediumSystemFont(compact ? 9 : 10), color);
  }
  footer.addSpacer(null);
  if (checkSchedule && typeof footer.setAction === "function") {
    const label = "Проверить расписание";
    const button = widgetHorizontal(footer, 0, height);
    button.setPadding(0, 8, 0, 8);
    button.cornerRadius = 9;
    button.backgroundColor = colors.selection;
    widgetText(button, label, Font.semiboldSystemFont(10), colors.accent);
    button.setAction(label, { id: SCHEDULE_CHECK_ACTION });
    footer.addSpacer(null);
  }
  if (updateUrl) {
    widgetText(footer, "↑ Обновить", Font.semiboldSystemFont(10), colors.accent).url = updateUrl;
  } else if (updated) {
    widgetText(footer, updated, Font.regularSystemFont(9), colors.secondary);
  }
  if (trailing) {
    if (updated || updateUrl) footer.addSpacer(null);
    widgetText(footer, trailing, Font.semiboldSystemFont(10), colors.secondary);
  }
}

function widgetSmall(widget, model, colors) {
  const heading = widgetHorizontal(widget, 5, 18);
  widgetText(heading, model.group || "Расписание", Font.boldSystemFont(15), colors.primary);
  heading.addSpacer(null);
  if (model.group) widgetSymbol(heading, "graduationcap", colors.accent, 15);
  widget.addSpacer(4);
  const card = widget.addStack();
  card.layoutVertically();
  card.setPadding(4, 7, 4, 7);
  card.cornerRadius = 9;
  card.backgroundColor = colors.selection;
  const lesson = model.focus;
  const caption = lesson ? model.focusLabel : model.group ? widgetJoin(model.title, model.dateLabel) : "";
  if (caption) {
    const badge = widgetHorizontal(card, 0, 12);
    widgetText(badge, caption, Font.semiboldSystemFont(9), colors.accent);
    badge.addSpacer(null);
  }
  if (lesson) {
    widgetText(card, lesson.shortDiscipline, Font.boldSystemFont(16), colors.primary, 2);
    const when = widgetJoin(lesson.dateLabel, widgetRange(lesson));
    widgetText(card, when, Font.semiboldSystemFont(12), colors.accent);
    if (lesson.room) widgetText(card, "Ауд. " + lesson.room, Font.mediumSystemFont(11), colors.secondary);
  } else {
    if (model.dayFinished) widgetText(card, "Пары завершены", Font.mediumSystemFont(11), colors.secondary);
    else widgetText(card, model.stateLabel, Font.semiboldSystemFont(14), colors.primary, 2);
  }
  widgetFooter(widget, model, colors, { height: 12, compact: true });
}

function widgetMedium(widget, model, colors, updateUrl) {
  const layout = MEDIUM_LAYOUT;
  widgetTitle(widget, model.title, widgetJoin(model.group, model.dateLabel), colors, layout.header, 20);
  widget.addSpacer(layout.headerGap);
  if (model.mediumHint) {
    const line = widgetHorizontal(widget, 0, layout.row);
    widgetText(line, model.mediumHint, Font.mediumSystemFont(11), colors.accent);
  }
  for (const lesson of model.rows) widgetAgendaRow(widget, lesson, colors, layout.row);
  if (!model.rows.length && !model.hidden) widgetText(widget, model.stateLabel, Font.mediumSystemFont(13), colors.secondary, 2);
  widget.addSpacer(layout.footerGap);
  const trailing = widgetJoin(model.countLabel, model.hidden ? "Скрыто " + model.hidden : "");
  widgetFooter(widget, model, colors, { height: layout.footer, trailing, updateUrl });
}

function widgetLargeSection(widget, title, date, rows, hidden, empty, colors) {
  const layout = LARGE_LAYOUT;
  widget.addSpacer(layout.sectionGap);
  widgetTitle(widget, title, widgetJoin(date, hidden ? "Скрыто " + hidden : ""), colors, layout.section, 15);
  for (const lesson of rows) {
    if (lesson.detailed) widgetDetailedLesson(widget, lesson, colors);
    else widgetAgendaRow(widget, lesson, colors, layout.row, true);
  }
  if (!rows.length && !hidden) {
    const line = widgetHorizontal(widget, 0, layout.row);
    widgetText(line, empty, Font.mediumSystemFont(11), colors.secondary);
  }
}

function widgetLarge(widget, model, colors, checkSchedule, updateUrl) {
  const layout = LARGE_LAYOUT;
  widgetTitle(widget, model.group || "Расписание", model.dateLabel, colors, layout.header, 18);
  if (model.statusLabel) {
    const bar = widgetHorizontal(widget, 0, layout.status);
    widgetText(bar, model.statusLabel, Font.mediumSystemFont(11), colors.accent);
  }
  widgetLargeSection(widget, model.title, "", model.rows, model.hidden, model.stateLabel, colors);
  if (model.tomorrowLabel) {
    widgetLargeSection(widget, "Завтра", model.tomorrowDateLabel, model.tomorrowRows, model.tomorrowHidden, model.tomorrowMessage, colors);
  }
  widget.addSpacer(layout.footerGap);
  widgetFooter(widget, model, colors, { height: layout.footer, checkSchedule, updateUrl });
}

function widgetAccessory(widget, model) {
  const lesson = model.focus;
  const warning = model.issueShortLabel || model.issueLabel || model.sourceShortLabel || model.sourceLabel;
  const status = warning || model.stateLabel;
  const futureDate = lesson && (lesson.dateLabel !== model.dateLabel || model.title === "Завтра") ? lesson.dateLabel : "";
  const time = lesson?.start || "";
  const font = Font.semiboldSystemFont(12);
  if (model.family === "accessoryInline") {
    const active = lesson?.state === "current";
    const when = active && lesson.end ? `До ${lesson.end}` : time;
    const content = lesson ? widgetJoin(warning, futureDate, when, lesson.shortDiscipline) : status;
    widgetText(widget, content || "Расписание", font);
    return;
  }
  widget.addSpacer(null);
  if (model.family === "accessoryCircular") {
    widget.addAccessoryWidgetBackground = true;
    const iconRow = widgetHorizontal(widget);
    iconRow.addSpacer(null);
    widgetSymbol(iconRow, warning ? "exclamationmark.circle" : "calendar", null, 13);
    iconRow.addSpacer(null);
    widget.addSpacer(1);
    const detail = lesson?.state === "current" ? lesson.end || time : time;
    widgetText(widget, detail || model.group || "Пары", Font.semiboldSystemFont(12)).centerAlignText();
    let caption = warning || status;
    if (!warning && lesson) caption = lesson.state === "current" ? "Идёт" : futureDate || "Далее";
    if (caption) widgetText(widget, caption, Font.regularSystemFont(9)).centerAlignText();
  } else {
    const caption = lesson ? warning || (lesson.state === "current" ? "Сейчас" : futureDate || "Далее") : status;
    widgetText(widget, widgetJoin(model.group, caption) || "Расписание", Font.mediumSystemFont(11));
    if (lesson) {
      widgetText(widget, lesson.shortDiscipline, font, null, 2);
      const date = warning ? futureDate : "";
      widgetText(widget, widgetJoin(date, widgetRange(lesson), lesson.room), Font.regularSystemFont(10));
    }
  }
  widget.addSpacer(null);
}

function renderWidget(model, settings, { checkSchedule = false, updateUrl = "" } = {}) {
  const widget = new ListWidget();
  if (settings.telegramUrl) widget.url = settings.telegramUrl;
  if (model.refreshAt) widget.refreshAfterDate = model.refreshAt;
  if (model.family.startsWith("accessory")) {
    widgetAccessory(widget, model);
    return widget;
  }
  const colors = widgetPalette(settings.theme);
  widget.backgroundColor = colors.background;
  if (model.family === "small") {
    widget.setPadding(9, 9, 9, 9);
    widgetSmall(widget, model, colors);
  } else if (model.family === "medium") {
    widget.setPadding(MEDIUM_LAYOUT.padding, 12, MEDIUM_LAYOUT.padding, 12);
    widgetMedium(widget, model, colors, updateUrl);
  } else {
    widget.setPadding(LARGE_LAYOUT.padding, 14, LARGE_LAYOUT.padding, 14);
    widgetLarge(widget, model, colors, checkSchedule, updateUrl);
  }
  return widget;
}

async function presentWidget(widget, family) {
  const method = WIDGET_PREVIEW_METHODS[family];
  if (!method || typeof widget[method] !== "function") return false;
  await widget[method]();
  return true;
}

if (typeof module !== "undefined" && typeof Script === "undefined") {
  module.exports = { parseWidgetParameter, dateAt, shiftDate, validateDay, validateNext, validateGroups, selectLessons, lessonState,
    buildViewModel, makeCache, loadResource, loadSchedule, renderWidget, presentWidget, shortenDiscipline, homeWidgetHeight, sha256 };
} else {
  await runScriptable();
}
