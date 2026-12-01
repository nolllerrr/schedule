// Variables used by Scriptable.
// icon-color: blue; icon-glyph: calendar;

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

function shortDate(date) {
  return `${date.slice(8, 10)}.${date.slice(5, 7)}`;
}

function lessonRow(lesson, now, timezone) {
  const time = value => value === null ? "" : timeAt(instant(value), timezone);
  const distinctDetails = [...new Set(lesson.segments.map(segment =>
    [segment.room && `Ауд. ${segment.room}`, segment.teacher].filter(Boolean).join(" · ")).filter(Boolean))];
  return {
    label: lesson.label || (lesson.number === null ? "Занятие" : `${lesson.number} пара`),
    discipline: lesson.discipline.trim() || "Дисциплина уточняется", room: lesson.room || "", teacher: lesson.teacher || "",
    start: time(lesson.start_at), end: Number.isFinite(lessonEnd(lesson)) ? time(lesson.end_at) : "",
    state: lessonState(lesson, now), replacement: lesson.replacement || "",
    dateLabel: shortDate(lesson.date), detail: distinctDetails.length > 1 ? distinctDetails.join(" / ") : "",
  };
}

function visibleLessons(lessons, focus, limit) {
  const index = lessons.indexOf(focus);
  const offset = index < limit ? 0 : Math.min(index - 1, lessons.length - limit);
  return lessons.slice(offset, offset + limit);
}

const ISSUE_LABELS = {
  offline: ["Нет интернета", "Нет сети"], api: ["API недоступен", "Сбой API"], group: ["Группа не найдена", "Нет группы"],
  setup: ["Откройте скрипт для настройки", "Настройка"], parameter: ["Проверьте параметр виджета", "Параметр"],
};

function buildViewModel({ family, settings, today = null, tomorrow = null, next = null, alternative = null, now, issue = null }) {
  const timezone = settings.timezone || DEFAULTS.timezone;
  const todayDate = dateAt(now, timezone);
  const tomorrowDate = shiftDate(todayDate, 1);
  const tomorrowMode = settings.mode === "tomorrow";
  const auto = !tomorrowMode && settings.mode !== "today";
  const displayDate = tomorrowMode ? tomorrowDate : todayDate;
  const primary = tomorrowMode ? tomorrow : today;
  const mainDay = primary?.data?.date === displayDate ? primary.data : null;
  const followingDay = tomorrow?.data?.date === tomorrowDate ? tomorrow.data : null;
  const lessons = selectLessons(mainDay?.lessons || [], settings.subgroup);
  const tomorrowLessons = selectLessons(followingDay?.lessons || [], settings.subgroup);
  const current = lessons.find(lesson => lessonState(lesson, now) === "current");
  const unknown = lessons.find(lesson => lessonState(lesson, now) === "unknown");
  const localNext = upcomingLessons(lessons, now)[0];
  const remoteNext = next?.data?.date === todayDate && next.data.next ? selectLessons([next.data.next], settings.subgroup)[0] : null;
  const alternativeNext = alternative?.lesson;
  const alternativeCurrent = !mainDay && alternativeNext?.date === todayDate && lessonState(alternativeNext, now) === "current" ? alternativeNext : null;
  const future = auto ? upcomingLessons([...tomorrowLessons, ...[remoteNext, alternativeNext].filter(Boolean)], now)[0] : null;
  const nearest = localNext || future;
  const compact = family === "small" || family.startsWith("accessory");
  const focusLesson = current || localNext || (compact ? alternativeCurrent || future || unknown : unknown);
  const focus = focusLesson ? lessonRow(focusLesson, now, timezone) : null;
  const hasTomorrow = family === "large" && !tomorrowMode && !!tomorrow;
  const limit = family === "medium" ? 5 : hasTomorrow ? 6 : 7;
  const rows = compact ? [] : visibleLessons(lessons, current || localNext, limit);
  const tomorrowLimit = Math.min(3, 7 - rows.length);
  const tomorrowRows = hasTomorrow ? tomorrowLessons.slice(0, tomorrowLimit) : [];
  const nextRecord = nearest === remoteNext ? next : nearest && nearest === alternativeNext ? alternative.record : tomorrow;
  const displayRecord = compact && focusLesson && !lessons.includes(focusLesson) ?
    (focusLesson === alternativeCurrent ? alternative.record : nextRecord) : primary;
  const displayed = [displayRecord, ...(hasTomorrow && followingDay ? [tomorrow] : []),
    ...(future && nearest === future ? [nextRecord] : [])].filter(record => record?.data);
  const sourceFailed = displayed.some(record => record.data.freshness.source_status === "unavailable");
  const stale = displayed.some(record => record.data.freshness.status === "stale" || record.issue || now - record.checkedAt >= 45 * MINUTE);
  const sourceUnknown = displayed.some(record => record.data.freshness.status === "unknown");
  const checkedAt = displayRecord?.data && displayRecord.checkedAt;
  const resolvedIssue = issue || primary?.issue || displayRecord?.issue || (hasTomorrow && tomorrow.issue) || (auto && next?.issue);
  const [issueLabel, issueShortLabel] = ISSUE_LABELS[resolvedIssue] || ["", ""];
  const dateText = tomorrowMode ? "Завтра" : "Сегодня";
  let stateLabel;
  if (resolvedIssue === "setup") stateLabel = "Виджет не настроен";
  else if (resolvedIssue === "parameter") stateLabel = "Ошибка настройки виджета";
  else if (current || compact && alternativeCurrent) stateLabel = "Пара идёт";
  else if (localNext || compact && !mainDay && future) stateLabel = tomorrowMode ? "Первая пара завтра" : "Следующая пара";
  else if (!mainDay) stateLabel = "Расписание недоступно";
  else if (mainDay.status === "not_published") stateLabel = "Расписание не опубликовано";
  else if (!lessons.length) stateLabel = `${dateText} нет занятий`;
  else if (unknown) stateLabel = "Время уточняется";
  else stateLabel = "Все пары закончились";
  const nextLabel = nearest ? ["Далее", nearest.date !== displayDate && shortDate(nearest.date),
    timeAt(instant(nearest.start_at), timezone), nearest.discipline].filter(Boolean).join(" · ") : "";
  const boundaries = [midnightAfter(now, timezone), ...[...lessons, ...tomorrowLessons, ...[nearest, alternativeCurrent].filter(Boolean)]
    .flatMap(lesson => [instant(lesson.start_at), lessonEnd(lesson)]).filter(value => value > now)];
  boundaries.push(primary?.retryAt > now ? primary.retryAt : now + CHECK_INTERVAL);
  const group = mainDay?.group.name || settings.group || "";
  return {
    family, group: group + (group && settings.subgroup ? ` · ${settings.subgroup}` : ""),
    dateLabel: shortDate(displayDate), title: dateText, stateLabel, issueLabel, issueShortLabel,
    updatedLabel: checkedAt ? `Проверено ${shortDate(dateAt(checkedAt, timezone))} ${timeAt(checkedAt, timezone)}` : "",
    sourceLabel: sourceFailed ? "Источник недоступен" : stale ? "Данные устарели" : sourceUnknown ? "Актуальность неизвестна" : "",
    sourceShortLabel: sourceFailed ? "Сбой источника" : stale ? "Устарело" : sourceUnknown ? "Не проверено" : "",
    focus, rows: rows.map(lesson => lessonRow(lesson, now, timezone)), hidden: compact ? 0 : lessons.length - rows.length,
    tomorrowLabel: hasTomorrow ? `Завтра · ${!followingDay ? "Нет данных" : followingDay.status === "not_published" ?
      "Не опубликовано" : tomorrowLessons.length ? shortDate(tomorrowDate) : "Нет занятий"}` : "",
    tomorrowRows: tomorrowRows.map(lesson => lessonRow(lesson, now, timezone)),
    tomorrowHidden: hasTomorrow ? tomorrowLessons.length - tomorrowRows.length : 0,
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
  const resource = (url, date, validate, cacheOnly) => loadResource({ url, key: [url, group, settings.subgroup, date],
    validate, request, cache, now, force, cacheOnly });
  const day = (date, cacheOnly = false) => resource(`${prefix}?${groupQuery}&date=${date}`, date,
    data => validateDay(data, group, date), cacheOnly);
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
  let tomorrow = family === "large" ? await day(tomorrowDate, blocked) : null;
  const todayLessons = selectLessons(primary?.data?.lessons || [], settings.subgroup);
  if (settings.mode === "today" || upcomingLessons(todayLessons, now).length) {
    return { settings: updatedSettings, today: primary, tomorrow };
  }
  const upcomingTomorrow = upcomingLessons(selectLessons(tomorrow?.data?.lessons || [], settings.subgroup), now);
  if (upcomingTomorrow.length && upcomingTomorrow[0].date === tomorrowDate && !settings.subgroup &&
      !todayLessons.some(lesson => lessonState(lesson, now) === "unknown")) {
    return { settings: updatedSettings, today: primary, tomorrow };
  }
  const next = await resource(`${prefix}/next?${groupQuery}`, todayDate, data => validateNext(data, group, todayDate),
    blocked || !!tomorrow?.issue);
  const candidate = next?.data?.next;
  if (blocked && !tomorrow) tomorrow = await day(tomorrowDate, true);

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

function demoSchedule(family, theme, scenario = "current") {
  const date = "2026-12-01";
  const nextDate = "2026-12-02";
  const timezone = DEFAULTS.timezone;
  const group = { id: "ДЕМО-21", name: "ДЕМО-21" };
  const freshness = { status: "fresh", source_status: "available", last_updated_at: "2026-12-01T06:00:00Z" };
  const titles = ["Инженерная графика", "Проектирование энергоэффективных зданий и сооружений",
    "Классный час", "Строительные материалы", "Технология строительных процессов", "Охрана труда", "Геодезия", "Физическая культура"];
  const starts = ["08:30", "10:10", "11:45", "12:30", "14:10", "15:50", "17:30", "19:10"];
  const ends = ["10:00", "11:40", "12:05", "14:00", "15:40", "17:20", "19:00", "20:40"];
  const makeLesson = (day, position) => {
    const index = position - 1;
    const number = index === 2 ? null : position <= 2 ? position : index;
    const discipline = titles[index];
    const teacher = "Александрова М. И.";
    const room = index === 7 ? "Спортивный зал" : String(201 + index);
    return { date: day, number, position, label: number === null ? "Классный час" : `${number} пара`, discipline, teacher, room,
      start_at: `${day}T${starts[index]}:00+03:00`, end_at: `${day}T${ends[index]}:00+03:00`, replacement: null,
      segments: [{ discipline, teacher, room, subgroup: null }] };
  };
  const now = instant(`${date}T${scenario === "finished" ? "21:05" : "10:30"}:00+03:00`);
  const todayLessons = scenario === "unpublished" ? [] : titles.map((_, index) => makeLesson(date, index + 1));
  const tomorrowLessons = [makeLesson(nextDate, 1), makeLesson(nextDate, 2)];
  const today = { data: { group, timezone, date, status: todayLessons.length ? "available" : "not_published", lessons: todayLessons, freshness },
    checkedAt: now - (scenario === "offline" ? 120 : 12) * MINUTE, issue: scenario === "offline" ? "offline" : null };
  const tomorrow = { data: { group, timezone, date: nextDate, status: "available", lessons: tomorrowLessons, freshness },
    checkedAt: today.checkedAt, issue: today.issue };
  const settings = { ...DEFAULTS, group: group.id, timezone, theme };
  return { settings, model: buildViewModel({ family, settings, today, tomorrow, now }) };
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

async function runScriptable() {
  const files = FileManager.local();
  const folder = files.joinPath(files.documentsDirectory(), "schedule-ios-widget");
  const cache = makeCache(files, files.joinPath(folder, "cache-v1"));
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
      const schedule = issue ? { settings } : await loadSchedule({ family, settings, cache, request: scriptableRequest, now: Date.now() });
      const model = buildViewModel({ family, ...schedule, now: Date.now(), issue });
      const widget = renderWidget(model, { ...settings, telegramUrl: issue ? "" : settings.telegramUrl });
      if (issue || !settings.telegramUrl) widget.url = URLScheme.forRunningScript();
      Script.setWidget(widget);
      return;
    }

    const action = await optionsAlert("Расписание", saved.group ? `Учебная группа ${saved.group}` : "Виджет ещё не настроен.",
      ["Настроить", "Проверить расписание", "Демо без сети"]);
    if (action === 0) return await configure(saved, cache, files, folder);
    if (action === 1) {
      if (!saved.apiBase || !saved.group) return await tell("Виджет не настроен", "Выберите «Настроить» при запуске скрипта.");
      const family = await previewFamily();
      if (!family) return;
      const schedule = await loadSchedule({ family, settings: saved, cache, request: scriptableRequest, now: Date.now(), force: true });
      return await showPreview(buildViewModel({ family, ...schedule, now: Date.now() }), schedule.settings);
    }
    if (action === 2) {
      const scenario = ["current", "finished", "unpublished", "offline"][await optionsAlert("Демо без сети", "Синтетические данные",
        ["Идёт пара", "Все пары закончились", "Расписание не опубликовано", "Нет интернета, есть кеш"])];
      if (!scenario) return;
      const family = await previewFamily();
      if (!family) return;
      const theme = THEMES[await optionsAlert("Тема предпросмотра", "", ["Как в системе", "Светлая", "Тёмная"])];
      if (!theme) return;
      const { model, settings } = demoSchedule(family, theme, scenario);
      return await showPreview(model, settings);
    }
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
    background: color("#F6F8FC", "#151A23"),
    primary: color("#141D2D", "#F0F4FA"),
    secondary: color("#4F6078", "#B2BDCE"),
    finished: color("#586980", "#A3B0C3"),
    accent: color("#174C9F", "#9AC1FF"),
    selection: color("#E2ECFF", "#203655"),
    warning: color("#804509", "#FFCC85"),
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

function widgetHorizontal(parent, spacing = 0) {
  const stack = parent.addStack();
  stack.layoutHorizontally();
  stack.centerAlignContent();
  stack.spacing = spacing;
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

function widgetHeader(widget, model, colors, small = false) {
  const header = widgetHorizontal(widget, 5);
  widgetSymbol(header, "calendar", colors.accent, small ? 12 : 13);
  widgetText(
    header, model.group || "Расписание", Font.semiboldSystemFont(small ? 16 : 17), colors.primary,
  );
  header.addSpacer(null);
  if (!small && model.title) {
    const date = widgetJoin(model.title, model.dateLabel);
    const dateColumn = header.addStack();
    dateColumn.size = new Size(108, 0);
    dateColumn.addSpacer(null);
    widgetText(dateColumn, date, Font.mediumSystemFont(11), colors.secondary);
  }
}

function widgetSlotLabel(lesson) {
  const numbered = /^(\d+)\s+пара$/iu.exec(lesson.label);
  if (numbered) return numbered[1];
  if (/^классный час$/iu.test(lesson.label)) return "Кл. ч.";
  return lesson.label;
}

function widgetCompactLesson(parent, lesson, colors) {
  const row = widgetHorizontal(parent, 5);
  row.size = new Size(0, 15);
  row.setPadding(0, 4, 0, 4);
  const color = widgetLessonColor(lesson, colors);
  if (lesson.state === "current") {
    row.backgroundColor = colors.selection;
    row.cornerRadius = 5;
  }
  const slot = row.addStack();
  slot.size = new Size(27, 0);
  widgetText(slot, widgetSlotLabel(lesson), Font.mediumSystemFont(10), color);
  const time = row.addStack();
  time.size = new Size(35, 0);
  widgetText(time, lesson.start || "—", Font.regularMonospacedSystemFont(10), color);
  widgetText(row, lesson.discipline, Font.mediumSystemFont(11), color);
  row.addSpacer(null);
  if (lesson.room) {
    const room = row.addStack();
    room.size = new Size(54, 0);
    room.addSpacer(null);
    widgetText(room, lesson.room, Font.regularSystemFont(10), color);
  }
}

function widgetDetailedLesson(parent, lesson, colors) {
  const row = widgetHorizontal(parent, 8);
  row.size = new Size(0, 26);
  row.setPadding(0, 4, 0, 4);
  const color = widgetLessonColor(lesson, colors);
  if (lesson.state === "current") {
    row.backgroundColor = colors.selection;
    row.cornerRadius = 6;
  }
  const slot = row.addStack();
  slot.layoutVertically();
  slot.size = new Size(76, 0);
  widgetText(slot, lesson.label, Font.semiboldSystemFont(10), color);
  widgetText(slot, widgetRange(lesson), Font.regularMonospacedSystemFont(10), color);
  const body = row.addStack();
  body.layoutVertically();
  const emphasis = lesson.state === "current" ? Font.semiboldSystemFont(11) : Font.mediumSystemFont(11);
  widgetText(body, lesson.discipline, emphasis, color);
  const room = lesson.room ? `Ауд. ${lesson.room}` : "";
  const detail = widgetJoin(lesson.replacement, lesson.detail || widgetJoin(room, lesson.teacher));
  if (detail) widgetText(body, detail, Font.regularSystemFont(10), colors.secondary);
  row.addSpacer(null);
}

function widgetFooter(widget, model, colors, hidden = 0, compact = false) {
  const short = compact || hidden > 0;
  const issue = short && model.issueShortLabel || model.issueLabel;
  const source = short && model.sourceShortLabel || model.sourceLabel;
  const warning = compact ? issue || source : widgetJoin(issue, source);
  const updated = compact && warning ? model.updatedLabel.replace(/^Проверено\s+/u, "") : model.updatedLabel;
  if (!warning && !updated && !hidden) return;
  widget.addSpacer(null);
  const footer = widgetHorizontal(widget, 4);
  const font = Font.regularSystemFont(compact ? 9 : 10);
  if (warning) widgetText(footer, warning, font, colors.warning);
  if (updated) {
    let time = footer;
    if (warning) {
      footer.addSpacer(null);
      time = footer.addStack();
      time.size = new Size(compact ? 60 : 108, 0);
      time.addSpacer(null);
    }
    widgetText(time, updated, font, colors.secondary);
  }
  if (hidden) {
    if (!warning || !updated) footer.addSpacer(null);
    const counter = footer.addStack();
    counter.size = new Size(54, 0);
    counter.addSpacer(null);
    widgetText(counter, `Скрыто ${hidden}`, Font.mediumSystemFont(10), colors.secondary);
  }
}

function widgetSmall(widget, model, colors) {
  widgetHeader(widget, model, colors, true);
  widget.addSpacer(5);
  const lesson = model.focus;
  if (model.stateLabel) {
    const statusColor = lesson?.state === "current" ? colors.accent : colors.secondary;
    widgetText(widget, model.stateLabel, Font.mediumSystemFont(11), statusColor, lesson ? 1 : 2);
  }
  if (lesson) {
    widget.addSpacer(3);
    const color = widgetLessonColor(lesson, colors);
    widgetText(widget, lesson.discipline, Font.semiboldSystemFont(15), color, 2);
    widget.addSpacer(3);
    widgetText(widget, widgetJoin(lesson.dateLabel, widgetRange(lesson)), Font.regularMonospacedSystemFont(10), color);
    if (lesson.room) {
      widget.addSpacer(2);
      widgetText(widget, `Ауд. ${lesson.room}`, Font.regularSystemFont(10), colors.secondary);
    }
  } else if (model.dateLabel && model.group) {
    widget.addSpacer(3);
    widgetText(widget, widgetJoin(model.title, model.dateLabel), Font.mediumSystemFont(10), colors.secondary);
  }
  widgetFooter(widget, model, colors, 0, true);
}

function widgetMedium(widget, model, colors) {
  widgetHeader(widget, model, colors);
  widget.addSpacer(5);
  let rows = model.rows;
  if (widgetDayFinished(model)) {
    rows = rows.slice(0, 4);
    widgetText(widget, model.stateLabel, Font.mediumSystemFont(9), colors.secondary);
    if (model.nextLabel) widgetText(widget, model.nextLabel, Font.mediumSystemFont(10), colors.primary);
  }
  for (const lesson of rows) widgetCompactLesson(widget, lesson, colors);
  if (!rows.length && model.stateLabel) {
    widgetText(widget, model.stateLabel, Font.mediumSystemFont(13), colors.secondary, 2);
  }
  if (!rows.length && model.nextLabel) {
    widget.addSpacer(4);
    widgetText(widget, model.nextLabel, Font.mediumSystemFont(11), colors.primary);
  }
  widgetFooter(widget, model, colors, model.hidden + model.rows.length - rows.length);
}

function widgetLarge(widget, model, colors) {
  widgetHeader(widget, model, colors);
  widget.addSpacer(6);
  const lesson = model.focus;
  if (lesson?.state === "current") {
    const now = widgetJoin("Сейчас", lesson.label, lesson.discipline);
    widgetText(widget, now, Font.semiboldSystemFont(11), colors.accent);
  } else if (model.stateLabel && (!model.rows.length || !lesson || widgetDayFinished(model))) {
    widgetText(widget, model.stateLabel, Font.mediumSystemFont(11), colors.secondary);
  }
  if (model.nextLabel) widgetText(widget, model.nextLabel, Font.mediumSystemFont(11), colors.primary);
  if (model.rows.length) widget.addSpacer(5);
  for (const item of model.rows) widgetDetailedLesson(widget, item, colors);
  if (model.tomorrowLabel) {
    widget.addSpacer(8);
    const header = widgetHorizontal(widget, 5);
    widgetText(header, model.tomorrowLabel, Font.semiboldSystemFont(13), colors.primary);
    if (model.tomorrowHidden) {
      header.addSpacer(null);
      widgetText(header, `Скрыто ${model.tomorrowHidden}`, Font.mediumSystemFont(10), colors.secondary);
    }
    if (model.tomorrowRows.length) widget.addSpacer(3);
    for (const item of model.tomorrowRows) widgetCompactLesson(widget, item, colors);
  }
  widgetFooter(widget, model, colors, model.hidden);
}

function widgetAccessory(widget, model) {
  const lesson = model.focus;
  const warning = model.issueShortLabel || model.issueLabel || model.sourceShortLabel || model.sourceLabel;
  const status = warning || model.stateLabel;
  const futureDate = lesson?.dateLabel !== model.dateLabel ? lesson?.dateLabel : "";
  const time = lesson?.start || "";
  const font = Font.semiboldSystemFont(12);
  if (model.family === "accessoryInline") {
    const active = lesson?.state === "current";
    const when = active && lesson.end ? `до ${lesson.end}` : time;
    const content = lesson ? widgetJoin(warning || (active ? "Идёт" : ""), futureDate, when, lesson.discipline) : status;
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
    widgetText(widget, widgetJoin(model.group, status) || "Расписание", Font.mediumSystemFont(11));
    if (lesson) {
      widgetText(widget, lesson.discipline, font, null, 2);
      const room = lesson.room ? `Ауд. ${lesson.room}` : "";
      widgetText(widget, widgetJoin(futureDate, widgetRange(lesson), room), Font.regularSystemFont(10));
    }
  }
  widget.addSpacer(null);
}

function renderWidget(model, settings) {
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
    widget.setPadding(11, 11, 11, 11);
    widgetSmall(widget, model, colors);
  } else if (model.family === "medium") {
    widget.setPadding(10, 12, 9, 12);
    widgetMedium(widget, model, colors);
  } else {
    widget.setPadding(13, 14, 11, 14);
    widgetLarge(widget, model, colors);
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
    buildViewModel, makeCache, loadResource, loadSchedule, demoSchedule, renderWidget, presentWidget };
} else {
  await runScriptable();
}
