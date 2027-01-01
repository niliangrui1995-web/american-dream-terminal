// Offline fixture for the four Worker feeds. No wall-clock waits or external requests.
import assert from "node:assert/strict";

export async function checkCacheRace(t,{read,success,older=success,failure,empty,ttlMs,errorMs,at=0}) {
  let clock=at,calls=0;
  const replies=[];
  t.mock.method(Date,"now",()=>clock);
  t.mock.method(globalThis,"fetch",async()=>{
    calls++;
    return (replies.shift()??failure)();
  });
  async function race(key,delay,late=failure) {
    const started=Promise.withResolvers(),release=Promise.withResolvers();
    replies.push(async()=>{started.resolve();await release.promise;return late(key)},()=>success(key));
    const first=read(key);
    await started.promise;
    const good=await read(key);
    clock+=delay;
    release.resolve();
    assert.notDeepEqual(good,empty);
    const expected=delay<ttlMs?good:empty;
    assert.deepEqual(await first,expected);
    assert.deepEqual(await read(key),expected);
  }
  await race("fresh",1000);
  assert.equal(calls,2);
  assert.deepEqual(await read("other"),empty);
  assert.equal(calls,3);
  clock=at+ttlMs;
  assert.deepEqual(await read("fresh"),empty);
  assert.equal(calls,4);
  clock+=errorMs-1;
  assert.deepEqual(await read("fresh"),empty);
  assert.equal(calls,4);
  clock++;
  await read("fresh");
  assert.equal(calls,5);
  await race("expired",ttlMs);
  assert.equal(calls,7);
  // Both requests start in the same clock tick. A late success must not
  // replace the more recent request's value or extend its original expiry.
  const expiry=clock+ttlMs;
  await race("both-successful",1000,older);
  assert.equal(calls,9);
  clock=expiry;
  assert.deepEqual(await read("both-successful"),empty);
  assert.equal(calls,10);
}
