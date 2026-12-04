const assert = require("node:assert/strict");
const { createHash } = require("node:crypto");
const { readFile } = require("node:fs/promises");
const path = require("node:path").posix;
const test = require("node:test");
const vm = require("node:vm");

const fixture = require("../examples/schedule-api.json");
let {
  buildViewModel,
  dateAt,
  homeWidgetHeight,
  lessonState,
  loadResource,
  loadSchedule,
  makeCache,
  parseWidgetParameter,
  selectLessons,
  sha256,
  shortenDiscipline,
  shiftDate,
  validateDay,
  validateGroups,
  validateNext,
} = {};
let widgetSource;

test.before(async () => {
  widgetSource = await readFile(require.resolve("../schedule-widget.js"), "utf8");
  const AsyncFunction = Object.getPrototypeOf(async function () {}).constructor;
  const scriptModule = { exports: {} };
  await new AsyncFunction("module", widgetSource)(scriptModule);
  ({
    buildViewModel,
    dateAt,
    homeWidgetHeight,
    lessonState,
    loadResource,
    loadSchedule,
    makeCache,
    parseWidgetParameter,
    selectLessons,
    sha256,
    shortenDiscipline,
    shiftDate,
    validateDay,
    validateGroups,
    validateNext,
  } = scriptModule.exports);
});

const GROUP = fixture.denseMonday.group.id;
const DATE = fixture.denseMonday.date;
const ZONE = fixture.denseMonday.timezone;
const API = "https://schedule.example.test";
const TIME = Date.parse("2026-12-07T07:30:00Z");
const HOUR = 60 * 60 * 1000;
const MINUTE = 60 * 1000;
const SETTINGS = { apiBase: API, group: GROUP, timezone: ZONE, mode: "auto", subgroup: "" };

class MemoryData {
  constructor(contents) { this.bytes = Buffer.from(contents); }
  getBytes() { return Array.from(this.bytes); }
  toRawString() { return this.bytes.toString("utf8"); }
}

class MemoryFileManager {
  constructor() {
    this.files = new Map();
    this.directories = new Set();
    this.clock = TIME;
  }

  joinPath(directory, name) {
    return path.join(directory, name);
  }

  fileExists(file) {
    return this.files.has(file) || this.directories.has(file);
  }

  isDirectory(file) {
    return this.directories.has(file);
  }

  createDirectory(directory) {
    this.directories.add(directory);
  }

  listContents(directory) {
    return [...this.files.keys()]
      .filter((file) => path.dirname(file) === directory)
      .map((file) => path.basename(file));
  }

  readString(file) {
    assert.ok(this.files.has(file), `Missing file ${file}`);
    return this.files.get(file).contents;
  }

  writeString(file, contents) {
    assert.ok(this.directories.has(path.dirname(file)), `Missing directory for ${file}`);
    this.files.set(file, { contents, updatedAt: new Date(this.clock) });
  }

  read(file) { return new MemoryData(this.readString(file)); }
  write(file, data) { this.writeString(file, data.toRawString()); }
  copy(source, destination) {
    assert.ok(!this.fileExists(destination), `Destination already exists ${destination}`);
    this.writeString(destination, this.readString(source));
  }

  fileSize(file) {
    return Buffer.byteLength(this.readString(file)) / 1024;
  }

  modificationDate(file) {
    return this.files.get(file)?.updatedAt ?? null;
  }

  move(source, destination) {
    assert.ok(this.files.has(source), `Missing source ${source}`);
    this.files.set(destination, this.files.get(source));
    this.files.delete(source);
  }

  remove(file) {
    this.files.delete(file);
    this.directories.delete(file);
  }
}

function cached(data, checkedAt = TIME, overrides = {}) {
  return { version: 1, data, checkedAt, etag: '"first"', retryAt: 0, issue: null, ...overrides };
}

function dayWithLessons(date, lessons) {
  return {
    ...fixture.denseMonday,
    date,
    status: lessons.length ? "available" : "no_lessons",
    lessons: lessons.map(lesson => ({
      ...lesson,
      date,
      start_at: lesson.start_at && `${date}${lesson.start_at.slice(10)}`,
      end_at: lesson.end_at && `${date}${lesson.end_at.slice(10)}`,
    })),
  };
}

function tomorrowPublication(now) {
  const published = dayWithLessons(fixture.emptyTuesday.date, fixture.denseMonday.lessons.slice(1, 4));
  published.freshness = { ...published.freshness, last_updated_at: new Date(now - 2 * MINUTE).toISOString() };
  return {
    published,
    forecast: { ...fixture.wednesdayNext, next: published.lessons[0], freshness: published.freshness },
    unpublished: { ...fixture.emptyTuesday, status: "not_published" },
  };
}

function dayResource(now, request, cache, { date = DATE, group = GROUP, subgroup = "" } = {}) {
  const url = `${API}/api/v1/schedule?group=${encodeURIComponent(group)}&date=${date}`;
  return {
    url,
    key: [url, subgroup],
    validate: (data) => validateDay(data, group, date),
    request,
    cache,
    now,
  };
}

function response(status, body = "", headers = {}) {
  return { status, headers, body: typeof body === "string" ? body : JSON.stringify(body) };
}

function widgetModel(family, overrides = {}) {
  return buildViewModel({
    family,
    settings: SETTINGS,
    today: cached(fixture.denseMonday),
    tomorrow: cached(fixture.emptyTuesday),
    next: null,
    now: TIME,
    issue: null,
    ...overrides,
  });
}

test("validates API v1 JSON for groups, published, empty, unpublished and future schedules", () => {
  assert.equal(validateGroups(fixture.groups), true);
  assert.equal(validateDay(fixture.denseMonday, GROUP, DATE), true);
  assert.equal(validateDay(fixture.sunday, GROUP, fixture.sunday.date), true);
  assert.equal(validateDay(fixture.emptyTuesday, GROUP, fixture.emptyTuesday.date), true);
  assert.equal(validateDay(fixture.unpublishedTuesday, "ДЕМО-22", fixture.unpublishedTuesday.date), true);
  assert.equal(validateNext(fixture.wednesdayNext, GROUP, DATE), true);
});

test("rejects malformed JSON payloads, cross-group data, invalid dates and ambiguous timestamps", () => {
  assert.equal(validateGroups({ ...fixture.groups, timezone: "Not/A_Zone" }), false);
  assert.equal(validateGroups({ ...fixture.groups, groups: [null] }), false);
  assert.equal(validateDay(fixture.denseMonday, "ДЕМО-22", DATE), false);
  assert.equal(validateDay(fixture.denseMonday, GROUP, "2026-12-08"), false);
  assert.equal(validateDay({ ...fixture.denseMonday, status: "available", lessons: [] }, GROUP, DATE), false);
  assert.equal(validateDay({ ...fixture.denseMonday, status: "no_lessons" }, GROUP, DATE), false);
  const brokenTime = structuredClone(fixture.denseMonday);
  brokenTime.lessons[0].start_at = "2026-12-07T08:15:00";
  assert.equal(validateDay(brokenTime, GROUP, DATE), false);
  brokenTime.lessons[0].start_at = { slice: 3 };
  assert.equal(validateDay(brokenTime, GROUP, DATE), false);
  const brokenSegment = structuredClone(fixture.denseMonday);
  brokenSegment.lessons[0].segments[0].room = { number: 115 };
  assert.equal(validateDay(brokenSegment, GROUP, DATE), false);
  const impossibleDate = { ...fixture.sunday, date: "2026-11-31" };
  assert.equal(validateDay(impossibleDate, GROUP, impossibleDate.date), false);
  assert.equal(validateNext({ ...fixture.wednesdayNext, next: [] }, GROUP, DATE), false);
});

test("uses start-inclusive, end-exclusive current lesson bounds and preserves unknown times", () => {
  const active = fixture.denseMonday.lessons[2];
  assert.equal(lessonState(active, Date.parse(active.start_at) - 1), "upcoming");
  assert.equal(lessonState(active, Date.parse(active.start_at)), "current");
  assert.equal(lessonState(active, Date.parse(active.end_at) - 1), "current");
  assert.equal(lessonState(active, Date.parse(active.end_at)), "finished");
  assert.equal(lessonState({ ...active, end_at: null }, Date.parse(active.start_at) - 1), "upcoming");
  assert.equal(lessonState({ ...active, end_at: null }, Date.parse(active.start_at)), "unknown");
  assert.equal(lessonState({ ...active, start_at: null, end_at: null }, TIME), "unknown");
  const inconsistent = { ...active, end_at: active.start_at };
  assert.equal(validateDay({ ...fixture.denseMonday, lessons: [inconsistent] }, GROUP, DATE), true);
  assert.equal(lessonState(inconsistent, Date.parse(active.start_at)), "unknown");
});

test("gets calendar dates in the institution timezone across midnight and DST", () => {
  const sunday = Date.parse("2026-12-06T20:59:59Z");
  const monday = Date.parse("2026-12-06T21:00:00Z");
  assert.equal(dateAt(sunday, ZONE), "2026-12-06");
  assert.equal(dateAt(monday, ZONE), "2026-12-07");
  assert.equal(dateAt(monday, "America/Los_Angeles"), "2026-12-06");
  assert.equal(dateAt(Date.parse("2026-03-29T22:00:00Z"), "Europe/Berlin"), "2026-03-30");
  assert.equal(dateAt(Date.parse("2026-03-28T22:00:00Z"), "Europe/Berlin"), "2026-03-28");
  assert.equal(shiftDate("2026-12-31", 1), "2027-01-01");
  assert.equal(shiftDate("2028-03-01", -1), "2028-02-29");
});

test("keeps subgroup discipline, teacher and room linked and includes common lessons", () => {
  const lesson = fixture.denseMonday.lessons[2];
  const groupOne = selectLessons(fixture.denseMonday.lessons, "1");
  const groupTwo = selectLessons(fixture.denseMonday.lessons, "2");
  assert.equal(groupOne[0].number, null);
  assert.equal(groupOne[0].discipline, "Разговоры о важном");
  assert.equal(groupOne[2].discipline, lesson.segments[0].discipline);
  assert.equal(groupOne[2].teacher, lesson.segments[0].teacher);
  assert.equal(groupOne[2].room, "205");
  assert.equal(groupTwo[2].discipline, lesson.segments[1].discipline);
  assert.equal(groupTwo[2].teacher, lesson.segments[1].teacher);
  assert.equal(groupTwo[2].room, "206");
  assert.equal(selectLessons([lesson], "9").length, 0);
  assert.equal(lesson.segments.length, 2);
  assert.equal(lesson.room, "205 / 206");
});

test("per-widget parameters keep two groups independent and preserve API case", () => {
  assert.deepEqual(parseWidgetParameter(null), {});
  assert.deepEqual(parseWidgetParameter("  ДЕМО-21 "), { group: "ДЕМО-21" });
  assert.deepEqual(parseWidgetParameter("дЕМО-22"), { group: "дЕМО-22" });
  assert.deepEqual(parseWidgetParameter("ДЕМО-21; subgroup=2; mode=tomorrow; theme=dark"), {
    group: "ДЕМО-21", subgroup: "2", mode: "tomorrow", theme: "dark",
  });
  assert.throws(() => parseWidgetParameter("ДЕМО-21;group=ДЕМО-22"));
  assert.throws(() => parseWidgetParameter("group=ДЕМО-21;mode=week"));
  assert.throws(() => parseWidgetParameter("и".repeat(129)));
});

test("keeps short discipline names and abbreviates long titles within the given text budget", () => {
  assert.equal(shortenDiscipline("Геодезия", 22), "Геодезия");
  assert.equal(shortenDiscipline("Основы финансовой грамотности", 25), "Основы фин. грамотности");
  assert.equal(shortenDiscipline("Системное программирование", 31), "Сист. прогр.");
  assert.equal(shortenDiscipline("Системное программирование / Подготовка и тестирование", 36), "Сист. прогр. / Под. и тест.");
  assert.equal(shortenDiscipline("Д/О машинное обучение и анализ данных", 32), "Д/О машин. обуч. и анализ данных");
  assert.equal(shortenDiscipline("Основы финансовой грамотности Д/О", 31), "Основы фин. грамотности Д/О");
  assert.equal(shortenDiscipline("Формирование компетенций по строительству", 28), "Формирование компетенций");
  const title = fixture.denseMonday.lessons[2].discipline;
  const shortened = shortenDiscipline(title, 44);
  assert.ok(Array.from(shortened).length <= 44);
  assert.match(shortened, /[А-Яа-яЁё]/u);
  assert.notEqual(shortened, title.slice(0, 44));
  const narrow = shortenDiscipline(title, 22);
  assert.ok(Array.from(narrow).length <= 22);
  assert.match(narrow, /[А-Яа-яЁё]/u);
  assert.equal(shortenDiscipline(title, 22), narrow);
});

test("uses ETag revalidation and skips redundant requests while a verified cache is recent", async () => {
  const cache = makeCache(new MemoryFileManager(), "/cache");
  const calls = [];
  async function request(url, headers) {
    calls.push({ url, headers });
    return calls.length === 1
      ? response(200, fixture.denseMonday, { eTaG: '"first"' })
      : response(304, "", { ETag: '"first"' });
  }

  const first = await loadResource(dayResource(TIME, request, cache));
  assert.deepEqual(first.data, fixture.denseMonday);
  assert.equal(first.checkedAt, TIME);
  assert.match(calls[0].url, /group=%D0/);
  await loadResource(dayResource(TIME + 1, request, cache));
  assert.equal(calls.length, 1);

  const later = TIME + 2 * HOUR;
  const rechecked = await loadResource(dayResource(later, request, cache));
  assert.equal(calls.length, 2);
  const conditional = Object.entries(calls[1].headers).find(([name]) => name.toLowerCase() === "if-none-match");
  assert.equal(conditional?.[1], '"first"');
  assert.equal(rechecked.checkedAt, later);
  assert.deepEqual(rechecked.data, first.data);
});

test("uses an exact cached schedule during network failure and preserves its last verification time", async () => {
  const cache = makeCache(new MemoryFileManager(), "/cache");
  const initial = dayResource(TIME, async () => response(200, fixture.denseMonday), cache);
  await loadResource(initial);
  const noConnection = async () => { throw Object.assign(new Error("No network route"), { code: -1009 }); };
  const staleNow = TIME + 2 * HOUR;
  const offline = await loadResource(dayResource(staleNow, noConnection, cache));
  assert.equal(offline.issue, "offline");
  assert.equal(offline.checkedAt, TIME);
  assert.deepEqual(offline.data, fixture.denseMonday);
  assert.deepEqual(cache.get(initial.key, initial.validate, staleNow).data, fixture.denseMonday);

  for (const options of [{ group: "ДЕМО-22" }, { date: "2026-12-08" }, { subgroup: "2" }]) {
    const other = await loadResource(dayResource(staleNow, noConnection, cache, options));
    assert.equal(other.issue, "offline");
    assert.equal(other.data, null);
  }

  const tooOld = await loadResource(dayResource(TIME + 15 * 24 * HOUR, noConnection, cache));
  assert.equal(tooOld.issue, "offline");
  assert.equal(tooOld.data, null);
});

test("classifies API failure, honors Retry-After and distinguishes an unknown group", async () => {
  const cache = makeCache(new MemoryFileManager(), "/cache");
  let requests = 0;
  const unavailable = async () => {
    requests += 1;
    return response(503, { error: { code: "schedule_unavailable", message: "Unavailable" } }, { "Retry-After": "300" });
  };
  const first = await loadResource(dayResource(TIME, unavailable, cache));
  assert.equal(first.issue, "api");
  assert.equal(first.data, null);
  await loadResource(dayResource(TIME + MINUTE, unavailable, cache));
  assert.equal(requests, 1);

  const unknown = async () => response(404, { error: { code: "group_not_found", message: "Unknown" } });
  const missing = await loadResource(dayResource(TIME, unknown, cache, { group: "ДЕМО-99" }));
  assert.equal(missing.issue, "group");
  assert.equal(missing.data, null);
});

test("bad API JSON and unexpected 304 cannot replace valid data or create an empty day", async () => {
  const cache = makeCache(new MemoryFileManager(), "/cache");
  await loadResource(dayResource(TIME, async () => response(200, fixture.denseMonday), cache));
  const invalid = await loadResource(dayResource(TIME + 2 * HOUR, async () => response(200, "{"), cache));
  assert.equal(invalid.issue, "api");
  assert.equal(invalid.checkedAt, TIME);
  assert.deepEqual(invalid.data, fixture.denseMonday);

  const unexpectedlyUnchanged = await loadResource(
    dayResource(TIME, async () => response(304), cache, { date: "2026-12-08" }),
  );
  assert.equal(unexpectedlyUnchanged.issue, "api");
  assert.equal(unexpectedlyUnchanged.data, null);
});

test("ignores a damaged, incompatible or mismatched cache entry", () => {
  const files = new MemoryFileManager();
  const cache = makeCache(files, "/cache");
  const { key, validate } = dayResource(TIME, null, cache);
  cache.set(key, cached(fixture.denseMonday), TIME);
  const [filename] = files.files.keys();
  assert.deepEqual(cache.get(key, validate, TIME).data, fixture.denseMonday);

  files.writeString(filename, "{broken JSON");
  assert.equal(cache.get(key, validate, TIME), null);
  cache.set(key, cached(fixture.denseMonday), TIME);
  const original = JSON.parse(files.readString(filename));
  files.writeString(filename, JSON.stringify({ ...original, version: 999 }));
  assert.equal(cache.get(key, validate, TIME), null);

  cache.set(key, cached(fixture.emptyTuesday), TIME);
  assert.equal(cache.get(key, validate, TIME), null);
});

test("requests only the selected date for a daytime Small widget and shares fresh cache on reopening", async () => {
  const cache = makeCache(new MemoryFileManager(), "/cache");
  const calls = [];
  const request = async (address) => {
    calls.push(new URL(address));
    return response(200, fixture.denseMonday);
  };
  const args = { cache, request, settings: SETTINGS, family: "small", now: TIME };
  const first = await loadSchedule(args);
  const second = await loadSchedule({ ...args, now: TIME + 1 });
  assert.equal(first.today.data.date, DATE);
  assert.deepEqual(second.today.data, first.today.data);
  assert.equal(calls.length, 1);
  assert.equal(calls[0].pathname, "/api/v1/schedule");
  assert.equal(calls[0].searchParams.get("group"), GROUP);
  assert.equal(calls[0].searchParams.get("date"), DATE);
});

test("after hours uses the next endpoint to cross days without scanning calendar dates", async () => {
  const cache = makeCache(new MemoryFileManager(), "/cache");
  const calls = [];
  const request = async (address) => {
    const url = new URL(address);
    calls.push(url.pathname);
    if (url.pathname === "/api/v1/schedule/next") return response(200, fixture.wednesdayNext);
    return response(200, fixture.denseMonday);
  };
  const now = Date.parse("2026-12-07T17:00:00Z");
  const result = await loadSchedule({ cache, request, settings: SETTINGS, family: "small", now });
  assert.equal(result.next.data.next.date, fixture.wednesdayNext.next.date);
  assert.deepEqual(calls, ["/api/v1/schedule", "/api/v1/schedule/next"]);
});

test("Medium auto fetches tomorrow's full schedule only once today's lessons end", async () => {
  const tomorrow = dayWithLessons(fixture.emptyTuesday.date, fixture.denseMonday.lessons.slice(1, 5));
  const calls = [];
  const request = async (address) => {
    const url = new URL(address);
    assert.equal(url.pathname, "/api/v1/schedule");
    const date = url.searchParams.get("date");
    calls.push(date);
    return response(200, date === DATE ? fixture.denseMonday : tomorrow);
  };
  const shared = { request, settings: SETTINGS, family: "medium" };
  const daytime = await loadSchedule({ ...shared, cache: makeCache(new MemoryFileManager(), "/cache"), now: TIME });
  assert.deepEqual(calls, [DATE]);
  assert.equal(daytime.today.data.date, DATE);

  calls.length = 0;
  const now = Date.parse("2026-12-07T17:00:00Z");
  const ended = await loadSchedule({ ...shared, cache: makeCache(new MemoryFileManager(), "/cache"), now });
  assert.deepEqual(calls, [DATE, tomorrow.date]);
  assert.equal(ended.tomorrow.data.date, tomorrow.date);
  assert.equal(widgetModel("medium", { ...ended, now }).title, "Завтра");
});

for (const family of ["large", "medium"]) {
  test(`${family} revalidates a reused negative tomorrow response once when a newer forecast finds a pair`, async () => {
    const now = Date.parse("2026-12-07T17:00:00Z");
    const { published, forecast, unpublished } = tomorrowPublication(now);
    const cache = makeCache(new MemoryFileManager(), "/cache");
    const tomorrowUrl = `${API}/api/v1/schedule?group=${encodeURIComponent(GROUP)}&date=${published.date}`;
    const tomorrowKey = [tomorrowUrl, GROUP, "", published.date];
    cache.set(tomorrowKey, cached(unpublished, now - 5 * MINUTE, { etag: '"unpublished"' }), now);

    const calls = [];
    const request = async (address, headers) => {
      const url = new URL(address);
      const date = url.searchParams.get("date");
      calls.push({ path: url.pathname, date, etag: headers["If-None-Match"] });
      if (url.pathname.endsWith("/next")) return response(200, forecast);
      if (date === DATE) return response(200, fixture.denseMonday);
      return response(200, published, { ETag: '"published"' });
    };

    const result = await loadSchedule({ family, settings: SETTINGS, cache, request, now });
    assert.deepEqual(calls, [
      { path: "/api/v1/schedule", date: DATE, etag: undefined },
      { path: "/api/v1/schedule/next", date: null, etag: undefined },
      { path: "/api/v1/schedule", date: published.date, etag: '"unpublished"' },
    ]);
    assert.deepEqual(result.tomorrow.data, published);
    assert.equal(cache.get(tomorrowKey, data => validateDay(data, GROUP, published.date), now).etag, '"published"');
    const model = widgetModel(family, { ...result, now });
    const rows = family === "large" ? model.tomorrowRows : model.rows;
    if (family === "medium") assert.equal(model.title, "Завтра");
    assert.deepEqual(rows.map(row => row.discipline), published.lessons.map(lesson => lesson.discipline));
  });
}

test("a cached forecast does not keep forcing tomorrow revalidation after a 304", async () => {
  const now = Date.parse("2026-12-07T17:00:00Z");
  const { published, forecast, unpublished } = tomorrowPublication(now);
  const cache = makeCache(new MemoryFileManager(), "/cache");
  const prefix = `${API}/api/v1/schedule`;
  const tomorrowUrl = `${prefix}?group=${encodeURIComponent(GROUP)}&date=${published.date}`;
  cache.set([tomorrowUrl, GROUP, "", published.date], cached(unpublished, now - MINUTE), now);
  const calls = [];
  const request = async (address) => {
    calls.push(address);
    if (address === tomorrowUrl) return response(304);
    if (new URL(address).pathname.endsWith("/next")) return response(200, forecast);
    return response(200, fixture.denseMonday);
  };

  const first = await loadSchedule({ family: "large", settings: SETTINGS, cache, request, now });
  assert.equal(first.tomorrow.checkedAt, now);
  assert.equal(calls.filter(address => address === tomorrowUrl).length, 1);
  const reopened = await loadSchedule({ family: "large", settings: SETTINGS, cache, request, now: now + MINUTE });
  assert.equal(calls.filter(address => address === tomorrowUrl).length, 1);
  assert.equal(widgetModel("large", { ...reopened, now: now + MINUTE }).tomorrowMessage, "Полный список недоступен");
});

test("an outage leaves tomorrow and the forecast cache-only even when they disagree", async () => {
  const now = Date.parse("2026-12-07T17:00:00Z");
  const { published, forecast, unpublished } = tomorrowPublication(now);
  const cache = makeCache(new MemoryFileManager(), "/cache");
  const prefix = `${API}/api/v1/schedule`;
  const groupQuery = `group=${encodeURIComponent(GROUP)}`;
  cache.set([`${prefix}?${groupQuery}&date=${published.date}`, GROUP, "", published.date], cached(unpublished, now - 5 * MINUTE), now);
  cache.set([`${prefix}/next?${groupQuery}`, GROUP, "", DATE], cached(forecast, now - MINUTE), now);
  const calls = [];
  const request = async (address) => {
    calls.push(new URL(address));
    throw Object.assign(new Error("Network connection failed (-1009)"), { code: -1009 });
  };

  const result = await loadSchedule({ family: "large", settings: SETTINGS, cache, request, now });
  assert.equal(calls.length, 1);
  assert.equal(calls[0].pathname, "/api/v1/schedule");
  assert.equal(calls[0].searchParams.get("date"), DATE);
  assert.equal(result.today.issue, "offline");
  assert.equal(result.tomorrow.data.status, "not_published");
  assert.deepEqual(result.next.data.next, forecast.next);
  assert.equal(widgetModel("large", { ...result, now }).tomorrowMessage, "Полный список недоступен");
});

test("shows a known dated lesson from an earlier forecast when the daily request fails offline", async () => {
  const cache = makeCache(new MemoryFileManager(), "/cache");
  const url = `${API}/api/v1/schedule/next?group=${encodeURIComponent(GROUP)}`;
  cache.set([url, GROUP, "", DATE], cached(fixture.wednesdayNext), TIME);
  const now = Date.parse(fixture.wednesdayNext.next.start_at) + MINUTE;
  const calls = [];
  const request = async (address) => {
    calls.push(new URL(address));
    throw Object.assign(new Error("Network connection failed (-1009)"), { code: -1009 });
  };
  const result = await loadSchedule({ family: "small", settings: SETTINGS, cache, request, now });
  const model = buildViewModel({ family: "small", ...result, now });
  assert.equal(calls.length, 1);
  assert.equal(calls[0].searchParams.get("date"), fixture.wednesdayNext.next.date);
  assert.equal(model.focus.discipline, fixture.wednesdayNext.next.discipline);
  assert.equal(model.focus.state, "current");
  assert.equal(model.focus.dateLabel, "09.12");
  assert.equal(model.issueShortLabel, "Нет сети");
  assert.match(model.updatedLabel, /07\.12/);
});

test("finds the nearest matching subgroup from the current published week", async () => {
  const baseLesson = fixture.wednesdayNext.next;
  const otherSubgroup = { ...baseLesson, segments: [{ ...baseLesson.segments[0], subgroup: "1" }] };
  const ownSubgroup = {
    ...baseLesson,
    number: 2,
    position: 2,
    label: "2 пара",
    discipline: "Строительное материаловедение",
    start_at: "2026-12-09T10:20:00+03:00",
    end_at: "2026-12-09T11:50:00+03:00",
    room: "206",
    segments: [{ ...baseLesson.segments[0], discipline: "Строительное материаловедение", room: "206", subgroup: "2" }],
  };
  const week = {
    group: fixture.denseMonday.group,
    timezone: ZONE,
    freshness: fixture.denseMonday.freshness,
    week_start: DATE,
    week_end: shiftDate(DATE, 6),
    days: Array.from({ length: 7 }, (_, index) => {
      const date = shiftDate(DATE, index);
      if (index === 0) return { date, status: "available", lessons: fixture.denseMonday.lessons };
      if (index === 2) return { date, status: "available", lessons: [otherSubgroup, ownSubgroup] };
      return { date, status: "not_published", lessons: [] };
    }),
  };
  const cache = makeCache(new MemoryFileManager(), "/cache");
  const calls = [];
  const request = async (address) => {
    const url = new URL(address);
    calls.push(url.pathname);
    assert.equal(url.searchParams.has("subgroup"), false);
    if (url.pathname.endsWith("/next")) return response(200, { ...fixture.wednesdayNext, next: otherSubgroup });
    if (url.pathname.endsWith("/week")) return response(200, week);
    return response(200, fixture.denseMonday);
  };
  const now = Date.parse("2026-12-07T17:00:00Z");
  const settings = { ...SETTINGS, subgroup: "2" };
  const schedule = await loadSchedule({ cache, request, settings, family: "small", now });
  const model = widgetModel("small", { ...schedule, now });
  assert.equal(model.focus.discipline, ownSubgroup.discipline);
  assert.equal(model.focus.room, "206");
  assert.deepEqual(calls, ["/api/v1/schedule", "/api/v1/schedule/next", "/api/v1/schedule/week"]);
});

test("Tomorrow mode fetches exactly the next school date across a device-day boundary", async () => {
  const cache = makeCache(new MemoryFileManager(), "/cache");
  const calls = [];
  const request = async (address) => {
    calls.push(new URL(address));
    return response(200, fixture.emptyTuesday);
  };
  const settings = { ...SETTINGS, mode: "tomorrow" };
  const now = Date.parse("2026-12-06T21:00:00Z");
  const result = await loadSchedule({ cache, request, settings, family: "large", now });
  assert.equal(calls.length, 1);
  assert.equal(calls[0].searchParams.get("date"), fixture.emptyTuesday.date);
  assert.equal(result.tomorrow.data.status, "no_lessons");
  const model = widgetModel("large", { ...result, now });
  assert.equal(model.rows.length, 0);
  assert.match(model.stateLabel, /завтра нет занятий/i);
});

test("retains genuinely separate files for multiple groups and bounds total cache files", () => {
  const files = new MemoryFileManager();
  const cache = makeCache(files, "/cache");
  const first = dayResource(TIME, null, cache);
  const second = dayResource(TIME, null, cache, { group: "ДЕМО-22", date: "2026-12-08" });
  cache.set(first.key, cached(fixture.denseMonday), TIME);
  cache.set(second.key, cached(fixture.unpublishedTuesday), TIME);
  assert.deepEqual(cache.get(first.key, first.validate, TIME).data, fixture.denseMonday);
  assert.deepEqual(cache.get(second.key, second.validate, TIME).data, fixture.unpublishedTuesday);

  for (let index = 1; index <= 300; index += 1) {
    files.clock = TIME + index;
    cache.set([first.url, String(index)], cached(fixture.denseMonday, files.clock), files.clock);
  }
  assert.ok(files.files.size < 300, `Unbounded cache kept ${files.files.size} files`);
  assert.deepEqual(cache.get([first.url, "300"], first.validate, files.clock).data, fixture.denseMonday);
});

test("prepares the current long Cyrillic lesson and both times for Small", () => {
  const model = widgetModel("small");
  assert.equal(model.group, GROUP);
  assert.equal(model.focus.state, "current");
  assert.match(model.focus.discipline, /^Архитектурное проектирование/);
  assert.equal(model.focus.start, "10:20");
  assert.equal(model.focus.end, "11:50");
  assert.match(model.focus.room, /205/);
  assert.equal(model.focusLabel, "СЕЙЧАС · 2 ПАРА");
  assert.ok(model.focus.shortDiscipline.length < model.focus.discipline.length);
  assert.ok(model.stateLabel);
});

test("keeps Medium dense-day rows bounded with visible current and muted finished states", () => {
  const model = widgetModel("medium");
  assert.ok(model.rows.some((row) => row.state === "current"));
  assert.ok(model.rows.some((row) => row.state === "finished"));
  assert.ok(model.rows.some((row) => row.state === "upcoming"));
  assert.ok(model.hidden > 0);
  assert.equal(model.rows.length + model.hidden, fixture.denseMonday.lessons.length);
  assert.ok(model.updatedLabel);
  assert.equal(model.freshnessLabel, "Актуально");
  assert.equal(model.countLabel, "6 пар");
});

test("Medium auto uses tomorrow's lessons after the end of school while Today mode keeps today's rows", () => {
  const now = Date.parse("2026-12-07T17:00:00Z");
  const tomorrow = cached(dayWithLessons(fixture.emptyTuesday.date, fixture.denseMonday.lessons.slice(4)), now);
  const automatic = widgetModel("medium", { now, tomorrow });
  const pinned = widgetModel("medium", { now, tomorrow, settings: { ...SETTINGS, mode: "today" } });

  assert.equal(automatic.title, "Завтра");
  assert.match(automatic.dateLabel, /08\.12/);
  assert.deepEqual(automatic.rows.map(row => row.discipline), tomorrow.data.lessons.map(lesson => lesson.discipline));
  assert.ok(automatic.rows.every(row => row.state === "upcoming"));
  assert.equal(pinned.title, "Сегодня");
  assert.ok(pinned.rows.length > 0);
  assert.ok(pinned.rows.every(row => row.state === "finished"));

  const untimedLesson = { ...fixture.denseMonday.lessons[0], start_at: null, end_at: null };
  const unconfirmed = widgetModel("medium", { now, tomorrow, today: cached(dayWithLessons(DATE, [untimedLesson]), now) });
  assert.equal(unconfirmed.title, "Сегодня");
  assert.equal(unconfirmed.rows[0].state, "unknown");

  const offline = widgetModel("medium", { now, tomorrow, today: cached(fixture.denseMonday, now, { issue: "offline" }) });
  assert.equal(offline.title, "Завтра");
  assert.equal(offline.freshnessLabel, "Нет сети");
});

test("Medium retains the ended day when tomorrow has no lessons or has not been published", () => {
  const now = Date.parse("2026-12-07T17:00:00Z");
  const empty = widgetModel("medium", { now, tomorrow: cached(fixture.emptyTuesday, now) });
  const unpublishedDay = { ...fixture.emptyTuesday, status: "not_published" };
  const unpublished = widgetModel("medium", { now, tomorrow: cached(unpublishedDay, now) });

  for (const model of [empty, unpublished]) {
    assert.equal(model.title, "Сегодня");
    assert.ok(model.rows.length > 0);
    assert.ok(model.rows.every(row => row.state === "finished"));
    assert.match(model.stateLabel, /законч/i);
  }
});

test("Medium gives a known later lesson priority over one completed row", () => {
  const now = Date.parse("2026-12-07T17:00:00Z");
  const model = widgetModel("medium", { now, next: cached(fixture.wednesdayNext, now) });
  assert.equal(model.title, "Сегодня");
  assert.match(model.mediumHint, /Далее · 09\.12 · 08:40/u);
  assert.equal(model.rows.length, 5);
  assert.equal(model.rows.length + model.hidden, fixture.denseMonday.lessons.length);
});

test("prepares Large with teacher details, current and next pair, and an empty tomorrow", () => {
  const model = widgetModel("large");
  const current = model.rows.find((row) => row.state === "current");
  assert.match(current.teacher, /Смирнова/);
  assert.equal(current.start, "10:20");
  assert.equal(current.end, "11:50");
  assert.ok(model.nextLabel);
  assert.match(model.tomorrowLabel, /завтра.*нет занят/i);
  assert.equal(model.tomorrowRows.length, 0);
  const unpublished = widgetModel("large", { tomorrow: cached({ ...fixture.emptyTuesday, status: "not_published" }) });
  assert.match(unpublished.tomorrowLabel, /завтра.*не опубликовано/i);
});

test("a newer cached forecast can identify tomorrow's next pair without inventing a full schedule", () => {
  const now = Date.parse("2026-12-07T17:00:00Z");
  const { forecast, unpublished } = tomorrowPublication(now);
  const model = widgetModel("large", {
    today: cached(null, 0, { issue: "offline" }),
    tomorrow: cached(unpublished, now - MINUTE),
    next: cached(forecast, now - 2 * MINUTE),
    now,
  });

  assert.equal(model.tomorrowMessage, "Полный список недоступен");
  assert.equal(model.tomorrowRows.length, 0);
  assert.match(model.nextLabel, /08\.12.*08:40/);
  assert.ok(model.nextLabel.includes(forecast.next.discipline));
  assert.equal(model.issueShortLabel, "Нет сети");
});

test("a newer verified empty schedule suppresses an obsolete forecast for the same date", () => {
  const now = Date.parse("2026-12-07T17:00:00Z");
  const { forecast, unpublished } = tomorrowPublication(now);
  const next = cached(forecast, now - MINUTE);
  const later = { ...forecast.freshness, last_updated_at: new Date(now - MINUTE).toISOString() };
  for (const [freshness, checkedAt] of [[later, now - 3 * MINUTE], [forecast.freshness, now]]) {
    const model = widgetModel("large", { today: cached(fixture.denseMonday, now),
      tomorrow: cached({ ...unpublished, freshness }, checkedAt), next, now });
    assert.equal(model.tomorrowMessage, "Не опубликовано");
    assert.equal(model.tomorrowRows.length, 0);
    assert.equal(model.nextLabel, "");
  }
});

test("a newer full tomorrow schedule takes priority over an obsolete forecast for the same date", () => {
  const now = Date.parse("2026-12-07T17:00:00Z");
  const { published, forecast } = tomorrowPublication(now);
  const later = { ...published, lessons: published.lessons.slice(1),
    freshness: { ...published.freshness, last_updated_at: new Date(now - MINUTE).toISOString() } };
  const model = widgetModel("large", { today: cached(fixture.denseMonday, now),
    tomorrow: cached(later, now - 3 * MINUTE), next: cached(forecast, now - MINUTE), now });
  assert.equal(model.tomorrowRows.length, later.lessons.length);
  assert.ok(model.nextLabel.includes(later.lessons[0].discipline));
  assert.ok(!model.nextLabel.includes(forecast.next.discipline));
});

test("a stale negative entry after an update failure does not announce tomorrow as unpublished", () => {
  const now = Date.parse("2026-12-07T17:00:00Z");
  const { unpublished } = tomorrowPublication(now);
  const directFailure = {
    today: cached(fixture.denseMonday, now), tomorrow: cached(unpublished, now - HOUR, { issue: "api" }),
  };
  const cacheOnly = {
    today: cached(null, 0, { issue: "offline" }), tomorrow: cached(unpublished, now - HOUR),
  };
  for (const records of [directFailure, cacheOnly]) {
    const model = widgetModel("large", { ...records, now });
    assert.equal(model.tomorrowMessage, "Не удалось проверить");
    assert.equal(model.tomorrowRows.length, 0);
    assert.equal(model.nextLabel, "");
  }
});

test("Large includes both complete days when the total fits", () => {
  const today = cached(dayWithLessons(DATE, fixture.denseMonday.lessons.slice(0, 6)));
  const tomorrow = cached(dayWithLessons(fixture.emptyTuesday.date, fixture.denseMonday.lessons.slice(0, 4)));
  const model = widgetModel("large", { today, tomorrow });

  assert.equal(model.rows.length, 6);
  assert.equal(model.tomorrowRows.length, 4);
  assert.equal(model.hidden, 0);
  assert.equal(model.tomorrowHidden, 0);
  assert.ok(model.rows.some(row => row.state === "current"));
  assert.ok(model.tomorrowRows.every(row => row.start && row.end));
});

test("Large breaks a dense two-day schedule into one bounded list with honest per-day counts", () => {
  const tomorrow = cached(dayWithLessons(fixture.emptyTuesday.date, fixture.denseMonday.lessons));
  const model = widgetModel("large", { tomorrow, height: 282 });

  assert.ok(model.rows.length > 0 && model.tomorrowRows.length > 0);
  assert.ok(model.hidden + model.tomorrowHidden > 0);
  assert.equal(model.rows.length + model.hidden, fixture.denseMonday.lessons.length);
  assert.equal(model.tomorrowRows.length + model.tomorrowHidden, tomorrow.data.lessons.length);
  assert.ok(model.rows.some(row => row.state === "current"));
});

test("Large adds detailed rows when the content has room for teachers and full lesson times", () => {
  const today = cached(dayWithLessons(DATE, fixture.denseMonday.lessons.slice(1, 4)));
  const tomorrow = cached(dayWithLessons(fixture.emptyTuesday.date, fixture.denseMonday.lessons.slice(1, 3)));
  const model = widgetModel("large", { today, tomorrow, height: 350 });

  assert.equal(model.hidden + model.tomorrowHidden, 0);
  const current = model.rows.find(row => row.state === "current");
  assert.equal(current.detailed, true);
  assert.ok(current.teacher && current.start && current.end);
});

test("uses representative compact and landscape iPhone widget heights in points", () => {
  const compact = { width: 375, height: 667 };
  const landscape = { width: 844, height: 390 };
  assert.equal(homeWidgetHeight("medium", compact), 148);
  assert.equal(homeWidgetHeight("large", compact), 324);
  assert.equal(homeWidgetHeight("medium", landscape), 158);
  assert.equal(homeWidgetHeight("large", landscape), 354);
});

test("prepares all three lock screen families with the same active slot", () => {
  for (const family of ["accessoryCircular", "accessoryInline", "accessoryRectangular"]) {
    const model = widgetModel(family);
    assert.equal(model.family, family);
    assert.equal(model.focus.state, "current");
    assert.equal(model.focus.end, "11:50");
    assert.equal(model.rows.length, 0);
  }
});

test("chooses the next pair across empty or unpublished days after today's schedule ends", () => {
  const now = Date.parse("2026-12-07T17:00:00Z");
  const model = widgetModel("small", {
    next: cached(fixture.wednesdayNext, now),
    now,
  });
  assert.equal(model.focus.state, "upcoming");
  assert.equal(model.focusLabel, "СЛЕДУЮЩАЯ ПАРА");
  assert.equal(model.focus.discipline, fixture.wednesdayNext.next.discipline);
  assert.match(model.focus.dateLabel, /9/);
  assert.ok(model.refreshAt > now);
});

test("Small promotes tomorrow's first pair when today's lessons have finished", () => {
  const now = Date.parse("2026-12-07T17:00:00Z");
  const tomorrow = cached(dayWithLessons(fixture.emptyTuesday.date, fixture.denseMonday.lessons.slice(1, 2)), now);
  const model = widgetModel("small", { now, tomorrow });
  assert.equal(model.focusLabel, "ЗАВТРА · 1 ПАРА");
  assert.equal(model.focus.state, "upcoming");
  assert.equal(model.focus.date, fixture.emptyTuesday.date);
  assert.equal(model.focus.discipline, tomorrow.data.lessons[0].discipline);
});

test("distinguishes an empty Sunday, an unpublished day, and an ended school day", () => {
  const sundayNow = Date.parse("2026-12-06T11:00:00Z");
  const emptySunday = widgetModel("medium", {
    today: cached(fixture.sunday, sundayNow),
    tomorrow: null,
    now: sundayNow,
  });
  const unpublished = widgetModel("medium", {
    settings: { group: "ДЕМО-22", timezone: ZONE, mode: "auto", subgroup: "" },
    today: cached(fixture.unpublishedTuesday, TIME + 24 * HOUR),
    tomorrow: null,
    now: TIME + 24 * HOUR,
  });
  const afterLast = widgetModel("medium", { now: Date.parse("2026-12-07T17:00:00Z") });
  assert.equal(emptySunday.rows.length, 0);
  assert.equal(unpublished.rows.length, 0);
  assert.match(`${emptySunday.title} ${emptySunday.stateLabel}`, /нет занят/i);
  assert.match(`${unpublished.title} ${unpublished.stateLabel}`, /не опубликовано/i);
  assert.match(`${afterLast.title} ${afterLast.stateLabel}`, /законч/i);
});

test("carries source staleness and refresh failures through to the visible status", () => {
  const staleDay = {
    ...fixture.denseMonday,
    freshness: { ...fixture.denseMonday.freshness, status: "stale", source_status: "unavailable" },
  };
  const model = widgetModel("large", { today: cached(staleDay, TIME - HOUR, { issue: "offline" }) });
  assert.ok(model.updatedLabel);
  assert.ok(model.sourceLabel);
  assert.ok(model.issueLabel);
  assert.ok(model.rows.length > 0);
});

test("drops previous-day lessons at school midnight even while they remain cached", () => {
  const now = Date.parse("2026-12-07T21:00:00Z");
  const model = widgetModel("medium", {
    tomorrow: null,
    now,
    issue: "offline",
  });
  assert.equal(model.rows.length, 0);
  assert.ok(model.issueLabel);
});

const PREVIEW_METHODS = [
  "presentSmall", "presentMedium", "presentLarge", "presentAccessoryRectangular", "presentAccessoryCircular", "presentAccessoryInline",
];

class NativeColor {
  constructor(value) { this.value = value; }
  static dynamic(light, dark) { return new NativeColor({ light, dark }); }
}

function addNativeColorProperty(node, property) {
  let color;
  Object.defineProperty(node, property, {
    get() { return color; },
    set(value) {
      if (!(value instanceof NativeColor)) throw new TypeError(`${property}: Expected value of type Color`);
      color = value;
    },
  });
}

class NativeStack {
  constructor() {
    this.children = [];
    addNativeColorProperty(this, "backgroundColor");
  }

  addStack() {
    const stack = new NativeStack();
    this.children.push(stack);
    return stack;
  }

  addText(text) {
    const node = { text, centerAlignText() {} };
    addNativeColorProperty(node, "textColor");
    this.children.push(node);
    return node;
  }

  addImage(image) {
    const node = { image };
    addNativeColorProperty(node, "tintColor");
    this.children.push(node);
    return node;
  }

  addSpacer(length) { this.children.push({ spacer: length }); }
  centerAlignContent() {}
  layoutHorizontally() {}
  layoutVertically() {}
  setPadding(...padding) { this.padding = padding; }
  setAction(title, { id }) { this.action = { title, id }; }
}

function flatten(stack) {
  return [stack, ...(stack.children || []).flatMap(flatten)];
}

function configuredFiles(settings = SETTINGS) {
  const files = new MemoryFileManager();
  const directory = "/documents/schedule-ios-widget";
  files.createDirectory("/documents");
  files.createDirectory(directory);
  files.writeString(`${directory}/settings-v1.json`, JSON.stringify({ telegramUrl: "", ...settings }));
  return files;
}

async function runNative({
  selections = [], textInputs = [], runsInWidget = false, widgetFamily = "small", widgetParameter, widgetAction,
  queryParameters, request, updateRequest, runUrl = "scriptable:///run",
  files = new MemoryFileManager(), cloudFiles, filename, now = TIME, source = widgetSource,
} = {}) {
  const state = { requests: 0, updateRequests: 0, completed: 0, alerts: [] };
  files.documentsDirectory = () => "/documents";
  class ListWidget extends NativeStack {}
  for (const method of PREVIEW_METHODS) {
    ListWidget.prototype[method] = function () {
      state.preview = { method, widget: this };
    };
  }
  class Size {
    constructor(width, height) { this.width = width; this.height = height; }
  }
  const methods = ["boldSystemFont", "semiboldSystemFont", "mediumSystemFont", "regularMonospacedSystemFont", "regularSystemFont"];
  const Font = Object.fromEntries(methods.map(method => [method, size => ({ method, size })]));
  await vm.runInNewContext(`(async () => { ${source}\n })()`, {
    Alert: class {
      fields = [];
      actions = [];
      addAction(action) { this.actions.push(action); }
      addCancelAction() {}
      addTextField(placeholder, value) { this.fields.push(textInputs.shift() ?? value); }
      textFieldValue(index) { return this.fields[index]; }
      async presentAlert() {
        assert.ok(selections.length, "Unexpected alert");
        state.alerts.push({ title: this.title, message: this.message, actions: this.actions });
        return selections.shift();
      }
    },
    Date: class extends Date { static now() { return now; } },
    FileManager: { local: () => files, iCloud: () => cloudFiles || assert.fail("iCloud is unavailable") },
    ListWidget, Color: NativeColor, Font, Size,
    Request: class {
      constructor(address) {
        this.address = new URL(address);
        this.backgroundUpdate = runsInWidget && this.address.hostname === "api.github.com";
        if (this.backgroundUpdate) state.updateRequests += 1;
        else state.requests += 1;
      }
      async loadString() {
        const handler = this.backgroundUpdate ? updateRequest || (() => response(200, [])) : request;
        assert.ok(handler, "Unexpected HTTP request");
        const result = await handler(this.address, this.headers);
        const destination = result.redirect && this.onRedirect?.({ url: result.redirect });
        this.response = { statusCode: result.redirect && !destination ? 302 : result.status, headers: result.headers,
          url: destination?.url || this.address.href };
        return result.body;
      }
      async load() { return new MemoryData(await this.loadString()); }
    },
    SFSymbol: { named: (name) => ({ image: name }) },
    Script: {
      complete() { state.completed += 1; },
      setWidget(widget) { state.widget = widget; },
    },
    UITable: class {
      rows = [];
      addRow(row) { this.rows.push(row); }
      async present() { this.rows.at(-1).onSelect(); }
    },
    UITableRow: class { addText() {} },
    URLScheme: { forRunningScript: () => runUrl },
    args: { widgetParameter, widgetAction, queryParameters },
    config: { runsInWidget, widgetFamily },
    module: { filename },
  });
  return state;
}

// The iPhone checklist covers native layout and text measurement.
test("Check Schedule dispatches all six previews from the real offline cache", async () => {
  for (const [familyIndex, method] of PREVIEW_METHODS.entries()) {
    const files = configuredFiles({ ...SETTINGS, mode: "today" });
    const cache = makeCache(files, "/documents/schedule-ios-widget/cache-v1");
    const url = `${API}/api/v1/schedule?group=${encodeURIComponent(GROUP)}&date=${DATE}`;
    cache.set([url, GROUP, "", DATE], cached(fixture.denseMonday, TIME - HOUR, { issue: "offline", retryAt: TIME + MINUTE }), TIME);
    const state = await runNative({ files, selections: [1, familyIndex] });
    assert.equal(state.completed, 1);
    assert.equal(state.requests, 0);
    assert.deepEqual(state.alerts[0].actions, ["Настроить", "Проверить расписание", "Проверить обновление"]);
    assert.equal(state.preview.method, method);
    assert.ok(Number.isFinite(+state.preview.widget.refreshAfterDate));
    const elements = flatten(state.preview.widget).filter(element => element.text);
    assert.ok(elements.some(element => /нет (сети|интернета)/i.test(element.text)));
    assert.ok(elements.every(element => element.lineLimit >= 1 && element.lineLimit <= 2));
  }
});

function updateFixture() {
  const currentVersion = /^const SCRIPT_VERSION = "([\d.]+)";/m.exec(widgetSource)[1];
  const [major, minor, patch] = currentVersion.split(".").map(Number);
  const version = `${major}.${minor}.${patch + 1}`;
  const tag = `scriptable-v${version}`;
  const url = `https://github.com/nolllerrr/schedule/releases/download/${tag}/schedule-widget.js`;
  const code = widgetSource.replace(`const SCRIPT_VERSION = "${currentVersion}";`, `const SCRIPT_VERSION = "${version}";`);
  const asset = { name: "schedule-widget.js", state: "uploaded", browser_download_url: url,
    size: Buffer.byteLength(code), digest: `sha256:${createHash("sha256").update(code).digest("hex")}` };
  return { version, url, code, release: { tag_name: tag, body: "Проверка обновления", draft: false, prerelease: false, assets: [asset] } };
}

function requestNoticeSchedule(url) {
  const date = url.searchParams.get("date");
  return response(200, date === DATE ? fixture.denseMonday : dayWithLessons(date, []));
}

test("Medium and Large share a daily update hint and preserve their normal widget action", async () => {
  const { release, code } = updateFixture();
  const telegramUrl = "https://t.me/DemoScheduleBot";
  const files = configuredFiles({ ...SETTINGS, mode: "today", telegramUrl });
  const runUrl = "scriptable:///run?scriptName=Schedule";
  const options = { files, runsInWidget: true, runUrl, request: requestNoticeSchedule };
  const medium = await runNative({ ...options, widgetFamily: "medium", updateRequest: async () => response(200, [release]) });
  const large = await runNative({ ...options, widgetFamily: "large", now: TIME + MINUTE,
    updateRequest: async () => assert.fail("A second GitHub check within a day") });

  assert.equal(medium.updateRequests, 1);
  assert.equal(large.updateRequests, 0);
  for (const state of [medium, large]) {
    const footer = flatten(state.widget.children.at(-1));
    assert.equal(footer.find(node => node.text === "↑ Обновить")?.url, `${runUrl}&scheduleWidgetUpdate=1`);
    assert.ok(!footer.some(node => node.text?.startsWith("Проверено")));
    assert.ok(footer.some(node => node.text === "● Актуально"));
    assert.equal(state.widget.url, telegramUrl);
    assert.equal(state.alerts.length, 0);
  }
  assert.ok(flatten(large.widget).some(node => node.action?.id === "check-schedule"));

  const upgraded = await runNative({ ...options, source: code, widgetFamily: "medium", now: TIME + 2 * MINUTE });
  assert.equal(upgraded.updateRequests, 0);
  assert.ok(flatten(upgraded.widget).some(node => node.text?.startsWith("Проверено")));

  const cleanFiles = configuredFiles({ ...SETTINGS, mode: "today" });
  const upToDate = await runNative({ ...options, files: cleanFiles, source: code, widgetFamily: "large",
    updateRequest: async () => response(200, [release]) });
  const olderCopy = await runNative({ ...options, files: cleanFiles, widgetFamily: "medium", now: TIME + MINUTE });
  assert.equal(upToDate.updateRequests, 1);
  assert.ok(!flatten(upToDate.widget).some(node => node.text === "↑ Обновить"));
  assert.equal(olderCopy.updateRequests, 0);
  assert.ok(flatten(olderCopy.widget).some(node => node.text === "↑ Обновить"));

  const nextDay = await runNative({ ...options, widgetFamily: "medium", now: TIME + 24 * HOUR,
    updateRequest: async () => response(200, []) });
  assert.equal(nextDay.updateRequests, 1);
  assert.ok(!flatten(nextDay.widget).some(node => node.text === "↑ Обновить"));
});

test("a failed automatic check leaves the schedule visible and waits a day before retrying", async () => {
  const files = configuredFiles({ ...SETTINGS, mode: "today" });
  const options = { files, runsInWidget: true, widgetFamily: "medium", request: requestNoticeSchedule };
  const failed = await runNative({ ...options, updateRequest: async () => response(429) });
  const repeated = await runNative({ ...options, now: TIME + MINUTE });
  const next = await runNative({ ...options, now: TIME + 24 * HOUR,
    updateRequest: async () => response(200, [updateFixture().release]) });

  assert.equal(failed.updateRequests, 1);
  assert.equal(repeated.updateRequests, 0);
  assert.ok(flatten(failed.widget).some(node => node.text === "● Актуально"));
  assert.ok(!flatten(failed.widget).some(node => node.text === "↑ Обновить"));
  assert.equal(next.updateRequests, 1);
  assert.ok(flatten(next.widget).some(node => node.text === "↑ Обновить"));
});

test("Small and Lock Screen widgets make no automatic update requests", async () => {
  const files = configuredFiles({ ...SETTINGS, mode: "today" });
  for (const widgetFamily of ["small", "accessoryRectangular", "accessoryCircular", "accessoryInline"]) {
    const state = await runNative({ files, runsInWidget: true, widgetFamily, request: requestNoticeSchedule,
      updateRequest: async () => response(200, [updateFixture().release]) });
    assert.equal(state.updateRequests, 0);
    assert.ok(!flatten(state.widget).some(node => node.text === "↑ Обновить"));
  }
});

test("the update link opens a fresh installation prompt without going through the script menu", async () => {
  const { release, version } = updateFixture();
  const files = configuredFiles({ ...SETTINGS, mode: "today" });
  const filename = "/documents/Расписание.js";
  files.writeString(filename, widgetSource);
  await runNative({ files, runsInWidget: true, widgetFamily: "medium", request: requestNoticeSchedule });

  const state = await runNative({ files, filename, selections: [-1], now: TIME + MINUTE,
    queryParameters: { scheduleWidgetUpdate: "1" }, request: async () => response(200, [release]) });
  assert.equal(state.requests, 1);
  assert.equal(state.completed, 1);
  assert.equal(state.alerts.length, 1);
  assert.equal(state.alerts[0].title, `Доступна версия ${version}`);
  assert.deepEqual(state.alerts[0].actions, ["Установить"]);
  assert.equal(files.readString(filename), widgetSource);
});

test("Scriptable SHA-256 agrees with Node for binary and Unicode assets", () => {
  for (const bytes of [Buffer.alloc(0), Buffer.from("abc"), Buffer.from("Расписание\r\n".repeat(80)), Buffer.from(widgetSource)]) {
    assert.equal(sha256(bytes), createHash("sha256").update(bytes).digest("hex"));
  }
});

for (const inCloud of [false, true]) {
  test(`a confirmed update replaces the ${inCloud ? "iCloud" : "local"} script in place and keeps a backup`, async () => {
    const fixture = updateFixture();
    const files = configuredFiles();
    const cloudFiles = inCloud ? new MemoryFileManager() : undefined;
    const destination = cloudFiles || files;
    const directory = inCloud ? "/icloud/Учёба" : "/documents/Учёба";
    if (cloudFiles) cloudFiles.documentsDirectory = () => "/icloud";
    destination.createDirectory(directory);
    const filename = `${directory}/Расписание.js`;
    const backup = `${directory}/Расписание (резервная копия).js`;
    const original = `// Scriptable editor metadata\r\n${widgetSource}`;
    destination.writeString(filename, original);
    if (inCloud) destination.writeString(backup, "// Previous backup");
    const move = destination.move.bind(destination);
    destination.move = (source, target) => {
      if ((target === filename || target === backup) && destination.fileExists(target)) {
        throw new Error("Could not move over the existing script");
      }
      move(source, target);
    };
    const settings = files.readString("/documents/schedule-ios-widget/settings-v1.json");

    const state = await runNative({ files, cloudFiles, filename, selections: [2, 0, 0], request: async (url, headers) => {
      if (url.hostname === "api.github.com") {
        assert.equal(url.pathname, "/repos/nolllerrr/schedule/releases");
        assert.equal(headers.Accept, "application/vnd.github+json");
        return response(200, [{ ...fixture.release, tag_name: "v999.0.0" }, fixture.release]);
      }
      assert.equal(url.href, fixture.url);
      assert.equal(headers.Accept, "application/octet-stream");
      return { ...response(200, fixture.code), redirect: "https://release-assets.githubusercontent.com/new-widget" };
    } });

    assert.equal(state.completed, 1);
    assert.equal(state.requests, 2);
    assert.equal(state.alerts[1].title, `Доступна версия ${fixture.version}`);
    assert.match(state.alerts[1].message, /Проверка обновления/u);
    assert.equal(state.alerts[2].title, "Скрипт обновлён");
    assert.equal(destination.readString(filename), fixture.code);
    assert.equal(destination.readString(backup), original);
    assert.equal(files.readString("/documents/schedule-ios-widget/settings-v1.json"), settings);
    assert.ok([...destination.files.keys()].every(name => !name.endsWith(".tmp")));

    const reopened = await runNative({ files, cloudFiles, filename, source: destination.readString(filename), selections: [2, 0],
      request: async () => response(200, [fixture.release]) });
    assert.equal(reopened.requests, 1);
    assert.equal(reopened.alerts[0].title, `Расписание · ${fixture.version}`);
    assert.equal(reopened.alerts[1].title, "Обновлений нет");
  });
}

test("cancelling the install leaves the script untouched and never downloads the asset", async () => {
  const fixture = updateFixture();
  const files = configuredFiles();
  const filename = "/documents/Расписание.js";
  files.writeString(filename, widgetSource);
  const state = await runNative({ files, filename, selections: [2, -1], request: async () => response(200, [fixture.release]) });
  assert.equal(state.requests, 1);
  assert.equal(state.completed, 1);
  assert.equal(files.readString(filename), widgetSource);
  assert.ok(!files.fileExists("/documents/Расписание (резервная копия).js"));
});

test("ignores unrelated and prerelease tags when no widget update is available", async () => {
  const fixture = updateFixture();
  const releaseList = [{ ...fixture.release, tag_name: "v999.0.0" }, { ...fixture.release, prerelease: true }, { ...fixture.release, draft: true }];
  const state = await runNative({ selections: [2, 0], request: async () => response(200, releaseList) });
  assert.equal(state.requests, 1);
  assert.equal(state.alerts[1].title, "Обновлений нет");
});

test("changed or mislabeled assets, foreign redirects and interrupted replacements keep the old script usable", async () => {
  const fixture = updateFixture();
  for (const problem of ["digest", "version", "redirect", "backup write", "interrupted write", "truncated write"]) {
    const files = configuredFiles();
    const filename = "/documents/Расписание.js";
    const backup = "/documents/Расписание (резервная копия).js";
    files.writeString(filename, widgetSource);
    const writeString = files.writeString.bind(files);
    files.writeString = (file, contents) => {
      if (file === backup && problem === "backup write") throw new Error("Backup could not be written");
      if (file === filename && contents === fixture.code) {
        if (problem === "interrupted write") {
          files.remove(file);
          throw new Error("Write was interrupted");
        }
        if (problem === "truncated write") return writeString(file, contents.slice(0, 100));
      }
      writeString(file, contents);
    };
    const release = problem === "version" ? { ...fixture.release, assets: [{ ...fixture.release.assets[0],
      size: Buffer.byteLength(widgetSource), digest: `sha256:${createHash("sha256").update(widgetSource).digest("hex")}` }] } : fixture.release;
    const state = await runNative({ files, filename, selections: [2, 0, 0], request: async (url) => {
      if (url.hostname === "api.github.com") return response(200, [release]);
      if (problem === "redirect") return { ...response(200, fixture.code), redirect: "https://example.org/foreign.js" };
      if (problem === "digest") return response(200, `!${fixture.code.slice(1)}`);
      return response(200, problem === "version" ? widgetSource : fixture.code);
    } });
    assert.equal(state.alerts[2].title, "Не удалось обновить скрипт", problem);
    assert.equal(files.readString(filename), widgetSource, problem);
    if (problem === "interrupted write" || problem === "truncated write") {
      assert.equal(files.readString(backup), widgetSource);
    } else {
      assert.ok(!files.fileExists(backup), problem);
    }
    assert.ok([...files.files.keys()].every(name => !name.endsWith(".tmp")));
  }
});

const currentDiscipline = fixture.denseMonday.lessons[2].discipline;
const lockScreenCases = [
  {
    family: "accessoryRectangular",
    lines: () => [[`${GROUP} · Сейчас`, 1], [shortenDiscipline(currentDiscipline, 44), 2], ["10:20–11:50 · 205 / 206", 1]],
  },
  { family: "accessoryCircular", lines: () => [["11:50", 1], ["Идёт", 1]], icon: "calendar" },
  { family: "accessoryInline", lines: () => [[`До 11:50 · ${shortenDiscipline(currentDiscipline, 22)}`, 1]] },
];

for (const { family, lines, icon } of lockScreenCases) {
  test(`renders the current lesson in ${family} with system colors`, async () => {
    const state = await runNative({
      files: configuredFiles({ ...SETTINGS, mode: "today" }), runsInWidget: true, widgetFamily: family,
      request: async () => response(200, fixture.denseMonday),
    });

    assert.equal(state.completed, 1);
    assert.equal(state.requests, 1);
    const elements = flatten(state.widget);
    const textNodes = elements.filter(element => element.text);
    assert.deepEqual(textNodes.map(({ text, lineLimit }) => [text, lineLimit]), lines());
    assert.deepEqual(elements.filter(element => element.image).map(element => element.image), icon ? [icon] : []);
    assert.ok(elements.every(element => element.textColor === undefined && element.tintColor === undefined));
  });
}

test("the Medium renderer shows tomorrow's rows, freshness and pair count in the automatic mode", async () => {
  const tomorrow = dayWithLessons(fixture.emptyTuesday.date, fixture.denseMonday.lessons.slice(4));
  const state = await runNative({
    files: configuredFiles(),
    runsInWidget: true,
    widgetFamily: "medium",
    now: Date.parse("2026-12-07T17:00:00Z"),
    request: async (url) => response(200, url.searchParams.get("date") === DATE ? fixture.denseMonday : tomorrow),
  });

  assert.equal(state.requests, 2);
  const texts = flatten(state.widget).map(element => element.text).filter(Boolean);
  assert.ok(texts.some(text => /^завтра(?=$|[\s,·])/iu.test(text)));
  assert.ok(texts.some(text => text.includes("Материаловедение")));
  assert.ok(texts.some(text => /Актуально/iu.test(text)));
  assert.ok(texts.some(text => /3 пары/iu.test(text)));
  assert.ok(!texts.some(text => text.includes("История архитектуры")));
});

test("the Small renderer keeps the ended state secondary when no later lesson is shown", async () => {
  const state = await runNative({
    files: configuredFiles({ ...SETTINGS, mode: "today" }),
    runsInWidget: true,
    now: Date.parse("2026-12-07T17:00:00Z"),
    request: async () => response(200, fixture.denseMonday),
  });
  const elements = flatten(state.widget);
  const ended = elements.find(element => element.text === "Пары завершены");
  assert.equal(ended?.font.size, 11);
  assert.ok(!elements.some(element => element.text === "Все пары закончились"));
});

test("the Large renderer places both day sections inside its compact iPhone height budget", async () => {
  const today = dayWithLessons(DATE, fixture.denseMonday.lessons.slice(0, 6));
  const tomorrow = dayWithLessons(fixture.emptyTuesday.date, fixture.denseMonday.lessons.slice(3));
  const state = await runNative({
    files: configuredFiles(),
    runsInWidget: true,
    widgetFamily: "large",
    request: async (url) => response(200, url.searchParams.get("date") === DATE ? today : tomorrow),
  });

  assert.equal(state.requests, 2);
  const texts = flatten(state.widget).map(element => element.text).filter(Boolean);
  assert.ok(texts.includes(GROUP));
  assert.ok(texts.indexOf(GROUP) < texts.indexOf("Сегодня"));
  assert.ok(texts.indexOf("Сегодня") < texts.indexOf("История архитектуры"));
  assert.ok(texts.indexOf("История архитектуры") < texts.indexOf("Завтра"));
  assert.ok(texts.indexOf("Завтра") < texts.indexOf("Основы геодезии"));
  assert.ok(!texts.some(text => /Скрыто/iu.test(text)));

  const [top, , bottom] = state.widget.padding;
  const usedHeight = state.widget.children.reduce((sum, element) => sum + (element.size?.height ?? element.spacer ?? 0), top + bottom);
  assert.ok(usedHeight <= homeWidgetHeight("large"), `Fixed layout uses ${usedHeight}pt`);
});

test("the Large footer action rechecks a fresh cache with ETags and updates the displayed check time", async () => {
  const telegramUrl = "https://t.me/DemoScheduleBot";
  const files = configuredFiles({ ...SETTINGS, mode: "today", telegramUrl });
  const options = { files, runsInWidget: true, widgetFamily: "large" };
  const first = await runNative({
    ...options,
    request: async url => response(200, url.searchParams.get("date") === DATE ? fixture.denseMonday : fixture.emptyTuesday,
      { ETag: '"first"' }),
  });
  const footer = first.widget.children.at(-1);
  const button = footer.children.find(element => element.action);
  assert.equal(first.widget.url, telegramUrl);
  assert.equal(button?.action.title, "Проверить расписание");
  assert.deepEqual(flatten(footer).map(element => element.text).filter(Boolean),
    ["● Актуально", button.action.title, "Проверено 07.12 10:30"]);

  const now = TIME + MINUTE;
  const normal = await runNative({ ...options, now });
  assert.equal(normal.requests, 0);
  const small = await runNative({ ...options, now, widgetFamily: "small", widgetAction: button.action });
  assert.equal(small.requests, 0);
  assert.ok(!flatten(small.widget).some(element => element.action));

  const checks = [];
  const checked = await runNative({
    ...options, now, widgetAction: button.action,
    request: async (url, headers) => {
      checks.push([url.searchParams.get("date"), headers["If-None-Match"]]);
      return response(304);
    },
  });
  assert.deepEqual(checks, [[DATE, '"first"'], [fixture.emptyTuesday.date, '"first"']]);
  assert.equal(checked.completed, 1);
  assert.equal(checked.alerts.length, 0);
  assert.ok(flatten(checked.widget).some(element => element.text === "Проверено 07.12 10:31"));

  const reloaded = await runNative({ ...options, now });
  assert.equal(reloaded.requests, 0);
  assert.ok(flatten(reloaded.widget).some(element => element.text === "Проверено 07.12 10:31"));
});

test("the Large footer action keeps the last schedule and honors Retry-After", async () => {
  const files = configuredFiles({ ...SETTINGS, mode: "today" });
  const options = { files, runsInWidget: true, widgetFamily: "large" };
  const first = await runNative({
    ...options,
    request: async url => response(200, url.searchParams.get("date") === DATE ? fixture.denseMonday : fixture.emptyTuesday),
  });
  const widgetAction = flatten(first.widget).find(element => element.action).action;
  const failure = await runNative({
    ...options, widgetAction, now: TIME + MINUTE,
    request: async () => response(429, "", { "Retry-After": "600" }),
  });
  assert.equal(failure.requests, 1);
  const retry = await runNative({ ...options, widgetAction, now: TIME + 7 * MINUTE });
  assert.equal(retry.requests, 0);
  const texts = flatten(retry.widget).map(element => element.text);
  assert.ok(texts.includes("● Сбой API"));
  assert.ok(texts.includes("Проверено 07.12 10:30"));
  assert.ok(texts.includes("История архитектуры"));
});

test("a new home widget prompts setup and opens the Scriptable script on tap", async () => {
  const state = await runNative({ runsInWidget: true });
  assert.equal(state.completed, 1);
  assert.equal(state.requests, 0);
  assert.equal(state.widget.url, "scriptable:///run");
  assert.ok(flatten(state.widget).some(element => /не настроен/i.test(element.text || "")));
  const large = await runNative({ runsInWidget: true, widgetFamily: "large" });
  assert.ok(!flatten(large.widget).some(element => element.action));
});

test("initial setup stores the catalog selection and a second widget can override its group", async () => {
  const files = new MemoryFileManager();
  const bot = "https://t.me/DemoScheduleBot";
  const configured = await runNative({
    files, selections: [0, 0, 0, 2, 2, 0], textInputs: [API, bot, "2"],
    request: async (url) => {
      assert.equal(url.pathname, "/api/v1/groups");
      return response(200, fixture.groups);
    },
  });
  assert.equal(configured.requests, 1);
  assert.equal(configured.completed, 1);
  const settings = JSON.parse(files.readString("/documents/schedule-ios-widget/settings-v1.json"));
  assert.equal(settings.group, "ДЕМО-22");
  assert.equal(settings.subgroup, "2");
  assert.equal(settings.timezone, ZONE);
  assert.equal(settings.theme, "dark");

  const overridden = await runNative({
    files, runsInWidget: true, widgetParameter: `${GROUP};subgroup=`,
    request: async (url) => {
      assert.equal(url.pathname, "/api/v1/schedule");
      assert.equal(url.searchParams.get("group"), GROUP);
      assert.equal(url.searchParams.get("date"), fixture.emptyTuesday.date);
      return response(200, fixture.emptyTuesday);
    },
  });
  assert.equal(overridden.requests, 1);
  assert.equal(overridden.completed, 1);
  assert.equal(overridden.widget.url, bot);
  assert.ok(flatten(overridden.widget).some(element => element.text === GROUP));
  assert.ok(flatten(overridden.widget).some(element => /завтра нет занятий/i.test(element.text || "")));
});
