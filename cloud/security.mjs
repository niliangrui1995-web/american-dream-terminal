// Only fixed event names, counters, times and abbreviated release commits enter this log.
const immediate = new Set(["login_limited", "api_limited", "publish_denied", "publish_failed"]);
const thresholds = new Map([["login_failed", 5], ["login_ok", 20]]);
const kinds = new Set([...immediate, ...thresholds.keys(), "publish_changed", "revoke_others", "revoke_all"]);
const windowSeconds = 600, day = 86400, capacity = 2048;
const seconds = () => Math.floor(Date.now() / 1000);
const validTime = n => Number.isSafeInteger(n) && n >= 0;

// Validate persisted data too. Never echo a damaged row or interpret it as a clean review.
function checked(row) {
  const {kind, started, at, count, alert, source, recent} = row;
  const limit = thresholds.get(kind) || 0;
  if (typeof recent !== "string" || recent.length > 360) throw new Error("Invalid event");
  const tail = JSON.parse(recent);
  if (!kinds.has(kind) || !validTime(started) || !validTime(at) || at < started || at-started >= windowSeconds ||
      !Number.isSafeInteger(count) || count < 1 || ![0, 1].includes(alert) ||
      (source !== "" && !(kind === "publish_changed" && typeof source === "string" && /^[a-f0-9]{12}$/.test(source))) ||
      !Array.isArray(tail) || tail.length > limit || tail.length < Math.min(limit, count) ||
      tail.some((t,i) => !validTime(t) || t > at || t <= at-windowSeconds || (i && t < tail[i-1])) ||
      (limit ? tail.at(-1) !== at || (!alert && tail.length === limit)
             : !!alert !== immediate.has(kind))) throw new Error("Invalid event");
  return {...row, tail};
}

export function createSecurityLog(db) {
  let ready = false, reviewedAt = null, writeFailed = false, retryAt = 0;
  const latest = new Map();
  function init() {
    if (ready) return;
    db.exec(`CREATE TABLE IF NOT EXISTS security_events (
      id INTEGER PRIMARY KEY, kind TEXT NOT NULL, started INTEGER NOT NULL, at INTEGER NOT NULL,
      count INTEGER NOT NULL, alert INTEGER NOT NULL, source TEXT NOT NULL, recent TEXT NOT NULL)`);
    db.exec("CREATE TABLE IF NOT EXISTS security_review (id INTEGER PRIMARY KEY, at INTEGER NOT NULL)");
    reviewedAt = db.exec("SELECT at FROM security_review WHERE id=1").toArray()[0]?.at ?? null;
    ready = true;
  }

  function save(e) {
    const values = [e.at, e.count, e.alert, JSON.stringify(e.tail)];
    if (e.id) {
      db.exec("UPDATE security_events SET at=?,count=?,alert=?,recent=? WHERE id=?", ...values, e.id);
    } else {
      e.id = db.exec(`INSERT INTO security_events(at,count,alert,recent,kind,started,source)
        VALUES(?,?,?,?,?,?,?) RETURNING id`, ...values, e.kind, e.started, e.source).toArray()[0].id;
      if (e.id > capacity) {
        db.exec("DELETE FROM security_events WHERE id<=?", e.id-capacity);
        for (const [kind, row] of latest) if (row.id <= e.id-capacity) latest.delete(kind);
      }
    }
    e.savedAt = e.at;
    e.dirty = false;
  }

  function record(kind, source = "") {
    if (!kinds.has(kind)) return false;
    try {
      init();
      const now = seconds();
      const commit = kind === "publish_changed" && typeof source === "string" && /^[a-fA-F0-9]{40}$/.test(source)
        ? source.slice(0, 12).toLowerCase() : "";
      let prev = latest.get(kind);
      if (!prev) {
        const row = db.exec("SELECT * FROM security_events WHERE kind=? ORDER BY id DESC LIMIT 1", kind).toArray()[0];
        if (row) prev = {...checked(row), savedAt:row.at};
      }
      // Carry just enough timestamps across adjacent groups to detect a rolling login burst.
      const limit = thresholds.get(kind);
      const tail = limit ? [...(prev?.tail || []), now].filter(t => t > now-windowSeconds && t <= now).slice(-limit) : [];
      const alert = immediate.has(kind) || (limit && tail.length === limit);
      // Samples carried from the previous group can expire before this group ends.
      // Keep the time of the last confirmed alert and start a fresh ordinary row.
      const same = prev && prev.source === commit && prev.at <= now && now-prev.started < windowSeconds &&
        (!prev.alert || alert);
      if (!same && prev?.dirty) save(prev);
      const e = {...(same ? prev : {kind, source:commit, started:now}),
        at:now, count:same ? prev.count+1 : 1, alert:alert ? 1 : 0, tail, dirty:true};
      // Persist first occurrences and threshold crossings immediately. Only batch repeats of durable alerts.
      if (!same || !prev.alert || now-prev.savedAt >= 30 || writeFailed) save(e);
      latest.set(kind, e);
      writeFailed = false;
      return true;
    } catch {
      writeFailed = true;
      return false;
    }
  }

  function review() {
    const now = seconds();
    if (now < retryAt) return false;
    try {
      init();
      const due = !validTime(reviewedAt) || reviewedAt > now || Math.floor(reviewedAt/day) !== Math.floor(now/day);
      for (const e of latest.values()) if (e.dirty && (due || now-e.savedAt >= 30)) save(e);
      if (due) {
        db.exec("DELETE FROM security_events WHERE at<=?", now-30*day);
        latest.clear();
        for (const row of db.exec("SELECT * FROM security_events").toArray()) checked(row);
        db.exec("INSERT INTO security_review VALUES(1,?) ON CONFLICT(id) DO UPDATE SET at=excluded.at", now);
        reviewedAt = now;
      }
      return !writeFailed;
    } catch {
      // A damaged audit table must not trigger another full scan on every market request.
      retryAt = now + 60;
      return false;
    }
  }

  function summary() {
    if (!review()) return null;
    try {
      for (const e of latest.values()) if (e.dirty) save(e);
      const now = seconds();
      // An ordinary login must not push either 24-hour reminder out of the summary.
      // Alerts and release notices are disjoint. Reserve their latest rows before
      // trimming, then display all selected rows in the original chronological order.
      const rows = db.exec(`WITH reminders AS (
        SELECT id, ROW_NUMBER() OVER (PARTITION BY alert ORDER BY at DESC,id DESC) AS position
        FROM security_events WHERE at>=? AND (alert=1 OR kind='publish_changed')
      ), chosen AS (
        SELECT * FROM security_events WHERE at>?
        ORDER BY (id IN (SELECT id FROM reminders WHERE position=1)) DESC,at DESC,id DESC LIMIT 20
      )
      SELECT * FROM chosen ORDER BY at DESC,id DESC`, now-day, now-30*day).toArray();
      const events = rows.map(row => {
        const {kind, at, count, alert, source} = checked(row);
        return {kind, at, count, alert:!!alert, ...(source ? {source} : {})};
      });
      return {reviewedAt, events};
    } catch {
      return null;
    }
  }
  return {record, review, summary};
}
