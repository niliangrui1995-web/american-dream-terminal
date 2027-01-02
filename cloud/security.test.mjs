import {test} from "node:test";
import assert from "node:assert/strict";
import {DatabaseSync} from "node:sqlite";
import {createSecurityLog} from "./security.mjs";

function fixture(t) {
  const db = new DatabaseSync(":memory:");
  t.after(() => db.close());
  const start = Date.UTC(2026, 5, 1) / 1000;
  let now = start;
  t.mock.method(Date, "now", () => now*1000);
  const sql = {exec(stmt, ...values) {
    const rows = db.prepare(stmt).all(...values);
    return {toArray:() => rows};
  }};
  return {db, sql, start, time:offset => {now=start+offset;}, log:createSecurityLog(sql)};
}

test("only allowlisted kinds and short release commits are stored or returned", t => {
  const {db, log, start} = fixture(t);
  const raw = "private@example.invalid";
  for (const kind of [raw, "constructor", "__proto__", null, {}, ["login_ok"]])
    assert.equal(log.record(kind, raw), false);
  assert.deepEqual(log.summary(), {reviewedAt:start, events:[]});
  const hash = "ABCDEF0123".repeat(4);
  log.record("login_ok", hash);
  log.record("revoke_others", raw);
  log.record("revoke_all", raw);
  log.record("publish_changed", raw);
  log.record("publish_changed", hash);
  const rows = db.prepare("SELECT * FROM security_events").all();
  assert.equal(rows.length, 5);
  assert.deepEqual(rows.map(r => r.source), ["", "", "", "", "abcdef0123ab"]);
  assert.ok(!JSON.stringify(rows).includes(raw));
  const events = log.summary().events;
  assert.ok(events.every(e => !e.alert));
  assert.deepEqual(events[0], {kind:"publish_changed", at:start, count:1, alert:false, source:"abcdef0123ab"});
  assert.ok(events.slice(1).every(e => !("source" in e)));
});

test("rolling login thresholds survive restarts, group boundaries and exact expiry", t => {
  const {sql, time, log} = fixture(t);
  for (const at of [0, 597, 598, 599, 600]) {
    time(at);
    log.record("login_failed");
    assert.equal(log.summary().events[0].alert, false);
  }
  const reopened = createSecurityLog(sql);
  time(601);
  reopened.record("login_failed");
  assert.equal(reopened.summary().events[0].alert, true);
  time(1201);
  reopened.record("login_failed");
  assert.equal(reopened.summary().events[0].alert, false);
  for (let i=0; i<19; i++) reopened.record("login_ok");
  assert.equal(reopened.summary().events[0].alert, false);
  reopened.record("login_ok");
  assert.equal(createSecurityLog(sql).summary().events[0].alert, true);
});

for (const [kind, threshold] of [["login_failed",5], ["login_ok",20]]) {
  test(kind+" stops refreshing a previous alert when the rolling burst ends", t => {
    const {log, sql, start, time} = fixture(t);
    log.record(kind);
    time(590);
    for (let i=1; i<threshold; i++) log.record(kind);
    // The next group initially reaches the threshold using the previous group's tail.
    time(600);
    log.record(kind);
    time(601);
    log.record(kind);
    time(1190);
    log.record(kind);
    const resumed = createSecurityLog(sql);
    assert.deepEqual(resumed.summary().events.slice(0,2), [
      {kind, at:start+1190, count:1, alert:false},
      {kind, at:start+601, count:2, alert:true},
    ]);
    // A new burst can still include the two unexpired samples from the alert.
    time(1191);
    for (let i=3; i<threshold; i++) resumed.record(kind);
    assert.equal(resumed.summary().events[0].alert, true);
  });
}

test("immediate alerts persist before repeated bursts are coalesced and periodically flushed", t => {
  const {sql, db, time, log, start} = fixture(t);
  log.review();
  const calls = t.mock.method(sql, "exec");
  for (const kind of ["login_limited", "api_limited", "publish_denied", "publish_failed"])
    for (let i=0; i<1000; i++) log.record(kind);
  assert.equal(calls.mock.calls.filter(c => /INSERT|UPDATE/.test(c.arguments[0])).length, 4);
  const counts = () => db.prepare("SELECT count FROM security_events WHERE alert=1").all().map(r => r.count);
  assert.deepEqual(counts(), [1, 1, 1, 1]);
  time(30);
  log.review();
  assert.deepEqual(counts(), [1000, 1000, 1000, 1000]);
  time(31);
  log.record("publish_failed");
  assert.deepEqual(log.summary().events[0], {kind:"publish_failed", at:start+31, count:1001, alert:true});
});

test("storage and summaries are bounded, daily review is persisted and expires old records", t => {
  const {log, sql, db, start, time} = fixture(t);
  for (let i=0; i<2050; i++) log.record("publish_changed", i.toString(16).padStart(12, "0").padEnd(40, "0"));
  const size = () => db.prepare("SELECT count(*) AS n FROM security_events").get().n;
  assert.equal(size(), 2048);
  const {events} = log.summary();
  assert.equal(events.length, 20);
  assert.equal(events[0].source, "000000000801");
  time(86399);
  assert.equal(createSecurityLog(sql).summary().reviewedAt, start);
  time(86400);
  assert.equal(log.summary().reviewedAt, start+86400);
  time(30*86400);
  assert.deepEqual(log.summary(), {reviewedAt:start+30*86400, events:[]});
  assert.equal(size(), 0);
});

test("a full summary keeps one latest alert and release for exactly 24 hours, in stable order", t => {
  const {log, sql, start, time} = fixture(t);
  log.record("login_limited");
  log.record("publish_changed", "a".repeat(40));
  time(2);
  log.record("api_limited");
  log.record("publish_changed", "b".repeat(40));
  log.record("publish_denied");
  log.record("publish_changed", "c".repeat(40));
  for (let i=1; i<=20; i++) {
    time(i*601);
    log.record("login_ok");
  }
  const normal = Array.from({length:20}, (_,i) =>
    ({kind:"login_ok", at:start+(20-i)*601, count:1, alert:false}));
  const retained = [...normal.slice(0,18),
    {kind:"publish_changed", at:start+2, count:1, alert:false, source:"c".repeat(12)},
    {kind:"publish_denied", at:start+2, count:1, alert:true}];
  assert.deepEqual(log.summary().events, retained);
  time(86402);
  const resumed = createSecurityLog(sql);
  assert.deepEqual(resumed.summary().events, retained);
  time(86403);
  assert.deepEqual(resumed.summary().events, normal);
});

test("recent reminders already visible are not duplicated and a damaged retained row is rejected", t => {
  const {log, db, start, time} = fixture(t);
  log.record("publish_failed");
  for (let i=1; i<=20; i++) {
    time(i*601);
    log.record("login_ok");
  }
  time(13000);
  log.record("publish_changed", "d".repeat(40));
  const events = log.summary().events;
  assert.equal(events.length, 20);
  assert.equal(events[0].kind, "publish_changed");
  assert.equal(events.at(-1).kind, "publish_failed");
  assert.equal(events.filter(e => e.kind==="login_ok").length, 18);
  db.exec("UPDATE security_events SET source='private' WHERE kind='publish_failed'");
  assert.equal(log.summary(), null);
  db.exec("UPDATE security_events SET source='' WHERE kind='publish_failed'");
  log.record("login_limited");
  const fresh = log.summary().events;
  assert.equal(fresh.length, 20);
  assert.deepEqual(fresh.slice(0,2).map(e => [e.kind,e.at]),
    [["login_limited",start+13000],["publish_changed",start+13000]]);
  assert.equal(fresh.filter(e => e.kind==="login_ok").length, 18);
});

test("missing storage, failed writes and damaged rows never report a clean log or throw", t => {
  const unavailable = createSecurityLog({exec() {throw new Error("private");}});
  assert.equal(unavailable.record("login_failed"), false);
  assert.equal(unavailable.review(), false);
  assert.equal(unavailable.summary(), null);
  const {log, db, sql, time} = fixture(t);
  log.review();
  db.exec("PRAGMA query_only=ON");
  assert.equal(log.record("login_ok"), false);
  assert.equal(log.summary(), null);
  db.exec("PRAGMA query_only=OFF");
  assert.equal(log.record("login_ok"), true);
  assert.equal(log.summary().events.length, 1);
  db.exec("UPDATE security_events SET source='private'");
  assert.equal(log.summary(), null);
  time(86400);
  assert.equal(log.review(), false);
  const calls = t.mock.method(sql, "exec");
  assert.equal(log.summary(), null);
  assert.equal(calls.mock.calls.length, 0);
  db.exec("UPDATE security_events SET source=''");
  time(86460);
  assert.equal(log.review(), true);
  assert.equal(log.summary().events.length, 1);
});
