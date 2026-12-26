import test from 'node:test';
import assert from 'node:assert/strict';
import { HeartbeatStore } from '../dist/core/store.js';
import { Watchdog } from '../dist/core/watchdog.js';

test('Watchdog - transitions to DEGRADED and DEAD upon missing heartbeats', () => {
  const store = new HeartbeatStore();
  const watchdog = new Watchdog(store, { checkIntervalMs: 50 });

  const events = [];
  watchdog.on('event', (e) => events.push(e));

  // Register with 100ms TTL and 100ms Grace
  const record = watchdog.recordPing({
    id: 'test-agent-1',
    name: 'Watcher Test',
    ttlSec: 0.1, // 100ms
    graceSec: 0.1 // 100ms
  });

  assert.equal(record.status, 'HEALTHY');
  assert.equal(events[0].type, 'ping');
  assert.equal(events[1].type, 'agent:registered');

  // Manually simulate time passing for deterministic testing
  const now = Date.now();
  record.lastPingAt = now - 150; // past 100ms TTL, within 200ms dead deadline

  watchdog.checkLiveness();
  assert.equal(record.status, 'DEGRADED');
  const degradedEv = events.find((e) => e.type === 'agent:degraded');
  assert.ok(degradedEv);
  assert.equal(degradedEv.agentId, 'test-agent-1');

  // Advance past dead deadline (TTL + Grace = 200ms)
  record.lastPingAt = now - 250;
  watchdog.checkLiveness();
  assert.equal(record.status, 'DEAD');
  const deadEv = events.find((e) => e.type === 'agent:dead');
  assert.ok(deadEv);
  assert.equal(deadEv.agentId, 'test-agent-1');

  // Revive agent
  watchdog.recordPing({ id: 'test-agent-1' });
  assert.equal(record.status, 'HEALTHY');
  const recoveredEv = events.find((e) => e.type === 'agent:recovered');
  assert.ok(recoveredEv);
  assert.equal(recoveredEv.agentId, 'test-agent-1');
});

test('Watchdog - graceful deregistration event', () => {
  const store = new HeartbeatStore();
  const watchdog = new Watchdog(store);

  let deregFired = false;
  watchdog.on('agent:deregistered', (e) => {
    assert.equal(e.agentId, 'worker-retire');
    assert.equal(e.reason, 'Task finished');
    deregFired = true;
  });

  watchdog.recordPing({ id: 'worker-retire' });
  const retired = watchdog.deregister('worker-retire', 'Task finished');

  assert.ok(retired);
  assert.equal(retired.status, 'DEREGISTERED');
  assert.equal(deregFired, true);
});

test('event snapshots remain accurate through rapid death, recovery and delayed notifier', async () => {
  const store = new HeartbeatStore();
  const watchdog = new Watchdog(store);
  const observed = [], notified = [];
  watchdog.on('event', event => observed.push(event));
  watchdog.addNotifier({ name: 'synthetic-first', async notify(event) {
    event.agent.tags.zone = 'mutated';
    event.agent.lastPayload.metadata = { nested: ['mutated'] };
  }});
  watchdog.addNotifier({ name: 'synthetic-second', async notify(event) {
    await new Promise(setImmediate); notified.push(event);
  }});
  const when = new Date(1000);
  const payload = { id: 'worker', name: 'original', seq: 1, ttlSec: .1, graceSec: .1, tags: { zone: 'a' }, metrics: { nested: { progress: 1 } }, metadata: { nested: ['one'], when } };
  const live = watchdog.recordPing(payload);
  payload.metrics.nested.progress = 999;
  payload.metadata.nested[0] = 'caller mutation';
  when.setTime(9999);
  live.lastPingAt = Date.now() - 1000;
  watchdog.checkLiveness();
  watchdog.recordPing({ id: 'worker', seq: 2, tags: { zone: 'b' }, metadata: { nested: ['two'] } });
  await new Promise(setImmediate);
  await new Promise(setImmediate);
  const transitions = observed.filter(event => event.type !== 'ping');
  for (const list of [transitions, notified]) {
    assert.deepEqual(list.map(event => [event.type, event.agent.status, event.agent.seq]), [
      ['agent:registered', 'HEALTHY', 1], ['agent:dead', 'DEAD', 1], ['agent:recovered', 'HEALTHY', 2]
    ]);
    assert.deepEqual(list[1].agent.lastPayload.metadata, { nested: ['one'], when: new Date(1000) });
    assert.equal(list[1].agent.lastPayload.metrics.nested.progress, 1);
    assert.deepEqual(list[1].agent.tags, { zone: 'a' });
    assert.equal(list[1].agent.history.at(-1).to, 'DEAD');
    assert.equal(list[1].agent.consecutiveMisses, 1);
    assert.equal(list[2].agent.history.at(-1).to, 'HEALTHY');
  }
  assert.equal(live, store.get('worker'));
  assert.equal(live.status, 'HEALTHY');
  assert.equal(live.seq, 2);
  assert.equal(live.tags.zone, 'b');
});

test('reentrant named listener and mutation cannot rewrite sibling event snapshots; once still works', () => {
  const store = new HeartbeatStore();
  const watchdog = new Watchdog(store);
  const observed = [], siblings = [];
  let onceCalls = 0;
  watchdog.once('ping', function (event) {
    assert.equal(this, watchdog); onceCalls++;
    event.agent.status = 'DEAD';
    event.agent.tags.zone = 'mutated';
    watchdog.recordPing({ id: 'worker', seq: 2, tags: { zone: 'b' } });
  });
  watchdog.on('ping', event => siblings.push(event));
  watchdog.on('event', event => observed.push(event));
  const live = watchdog.recordPing({ id: 'worker', seq: 1, tags: {zone:'a'} });
  assert.equal(onceCalls, 1);
  const registered = observed.find(e => e.type === 'agent:registered');
  assert.deepEqual([registered.agent.status,registered.agent.seq,registered.agent.tags.zone], ['HEALTHY',1,'a']);
  const firstPing = siblings.find(e => e.agent.seq === 1);
  assert.deepEqual([firstPing.agent.status,firstPing.agent.tags.zone], ['HEALTHY','a']);
  assert.equal(live.seq, 2);
  watchdog.deregister('worker');
  watchdog.recordPing({ id: 'worker', seq: 3 });
  assert.equal(observed.find(e => e.type === 'agent:deregistered').agent.status, 'DEREGISTERED');
});

test('opaque or cyclic local metadata is rejected before any existing liveness mutation', () => {
  const store = new HeartbeatStore(), watchdog = new Watchdog(store), events = [];
  watchdog.on('event', event => events.push(event));
  const live = watchdog.recordPing({ id: 'worker', seq: 1 });
  const old = structuredClone(live); const cyclic = {}; cyclic.self = cyclic;
  for (const metadata of [{ callback() {} }, cyclic, { buffer: new SharedArrayBuffer(1) }]) {
    assert.throws(() => watchdog.recordPing({ id: 'worker', seq: 2, metadata }), /plain data/);
    assert.deepEqual(live, old);
    assert.equal(events.length, 2);
  }
  assert.throws(() => store.registerOrUpdate({ id: 'other', metadata: { callback() {} } }), /plain data/);
  assert.equal(store.get('other'), undefined);
  watchdog.recordPing({ id: 'worker', seq: 2, metadata: { nested: [{progress: 2}] } });
  assert.equal(live.seq, 2);
});

test('obsolete deadline cannot expire a removed and re-registered ID during another worker callback', () => {
  const originalNow = Date.now;
  try {
    for (const delta of [1250, 2500]) {
      for (const replace of [true, false]) {
        let now = 100000; Date.now = () => now;
        const store = new HeartbeatStore(), w = new Watchdog(store), expiry = [];
        const old = {};
        for (const id of ['a','b','c']) old[id] = w.recordPing({id,seq:1,ttlSec:1,graceSec:1});
        const phase = delta > 2000 ? 'DEAD' : 'DEGRADED';
        const trigger = delta > 2000 ? 'agent:dead' : 'agent:degraded';
        w.on(trigger, event => {
          expiry.push(event);
          if (event.agentId === 'a') {
            if (replace) store.remove('b');
            w.recordPing({id:'b',seq:2,ttlSec:1,graceSec:1});
          }
        });
        now += delta; w.checkLiveness();
        assert.deepEqual(expiry.map(e=>[e.agentId,e.agent.status,e.agent.seq,e.agent.history.at(-1).to]), [['a',phase,1,phase],['c',phase,1,phase]]);
        const live = store.get('b');
        assert.equal(live.status, 'HEALTHY'); assert.equal(live.seq, 2); assert.equal(live.totalPings, replace ? 1 : 2);
        assert.equal(store.get('c').status, phase);
        if (replace) {
          assert.notEqual(live, old.b);
          assert.equal(store.updateStatus('b','DEAD','obsolete deadline',old.b),null);
          assert.equal(store.get('b').status,'HEALTHY');
        } else assert.equal(live, old.b);
      }
    }
  } finally { Date.now = originalNow; }
});
