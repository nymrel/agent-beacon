/**
 * @nymrel/agent-beacon
 * Watchdog engine: TTL expiration checker, dead-man's switch watchdog, and alert dispatcher.
 * Copyright (c) 2026 Nymrel / JalenBuilds LLC. MIT Licensed.
 */

import { EventEmitter } from 'node:events';
import { HeartbeatStore } from './store.js';
import {
  AgentRecord,
  BeaconConfig,
  BeaconEvent,
  HeartbeatPayload,
  Notifier
} from './types.js';

export class Watchdog extends EventEmitter {
  private readonly store: HeartbeatStore;
  private readonly checkIntervalMs: number;
  private timer: NodeJS.Timeout | null = null;
  private readonly notifiers: Notifier[] = [];
  private isRunning = false;

  constructor(store: HeartbeatStore, config: BeaconConfig = {}) {
    super();
    this.store = store;
    this.checkIntervalMs = config.checkIntervalMs ?? 1000;
  }

  /**
   * Add an alert notifier (e.g. Discord, Slack, Console, Webhook).
   */
  public addNotifier(notifier: Notifier): this {
    this.notifiers.push(notifier);
    return this;
  }

  /**
   * Get all registered notifiers.
   */
  public getNotifiers(): readonly Notifier[] {
    return this.notifiers;
  }

  /**
   * Start the periodic watchdog timer.
   */
  public start(): this {
    if (this.isRunning) return this;
    this.isRunning = true;
    this.timer = setInterval(() => this.checkLiveness(), this.checkIntervalMs);
    // Do not hold Node event loop open if watchdog is only thing running in scripts
    if (this.timer.unref) {
      this.timer.unref();
    }
    return this;
  }

  /**
   * Stop the watchdog timer.
   */
  public stop(): this {
    if (this.timer) {
      clearInterval(this.timer);
      this.timer = null;
    }
    this.isRunning = false;
    return this;
  }

  /**
   * Process an incoming heartbeat ping from an agent.
   */
  public recordPing(payload: HeartbeatPayload): AgentRecord {
    const result = this.store.registerOrUpdate(payload);
    const { record, isNew, previousStatus, statusChanged } = result;
    const snapshot = structuredClone(record);

    const pingEvent: BeaconEvent = {
      type: 'ping',
      agentId: record.id,
      timestamp: Date.now(),
      agent: snapshot,
      previousStatus
    };
    // Capture all events for this transition before any observer can reenter.
    let transition: BeaconEvent | undefined;

    if (isNew) {
      transition = {
        type: 'agent:registered',
        agentId: record.id,
        timestamp: Date.now(),
        agent: snapshot
      };
    } else if (statusChanged) {
      if (previousStatus === 'DEAD') {
        transition = {
          type: 'agent:recovered',
          agentId: record.id,
          timestamp: Date.now(),
          agent: snapshot,
          previousStatus,
          reason: `Agent '${snapshot.name}' revived and resumed heartbeats`
        };
      } else if (record.status === 'HEALTHY') {
        transition = {
          type: 'agent:healthy',
          agentId: record.id,
          timestamp: Date.now(),
          agent: snapshot,
          previousStatus
        };
      }
    }

    this.publishEvent(pingEvent, false);
    if (transition) this.publishEvent(transition, transition.type !== 'agent:healthy');
    return record;
  }

  /**
   * Gracefully deregister an agent when work completes.
   */
  public deregister(agentId: string, reason = 'Agent completed task gracefully'): AgentRecord | null {
    const record = this.store.deregister(agentId, reason);
    if (!record) return null;

    const deregEvent: BeaconEvent = {
      type: 'agent:deregistered',
      agentId: record.id,
      timestamp: Date.now(),
      agent: structuredClone(record),
      reason
    };
    this.publishEvent(deregEvent, true);

    return record;
  }

  /**
   * Inspect all registered agents against TTL deadlines.
   */
  public checkLiveness(): void {
    const now = Date.now();
    const records = this.store.list();

    for (const record of records) {
      // An earlier synchronous observer may remove/re-register this ID.
      // Never apply a retained object's deadline to its replacement.
      if (this.store.get(record.id) !== record || record.status === 'DEREGISTERED') {
        continue;
      }

      const elapsedMs = now - record.lastPingAt;
      const ttlDeadline = record.ttlMs;
      const deadDeadline = record.ttlMs + record.graceMs;

      if (elapsedMs > deadDeadline) {
        // Dead man's switch triggered!
        if (record.status !== 'DEAD') {
          const update = this.store.updateStatus(
            record.id,
            'DEAD',
            `Missed heartbeat deadline: ${Math.round(elapsedMs / 1000)}s elapsed (TTL: ${Math.round(record.ttlMs / 1000)}s + Grace: ${Math.round(record.graceMs / 1000)}s)`,
            record
          );
          if (update) {
            update.record.consecutiveMisses += 1;
            const deadEvent: BeaconEvent = {
              type: 'agent:dead',
              agentId: update.record.id,
              timestamp: now,
              agent: structuredClone(update.record),
              previousStatus: update.previousStatus,
              reason: `DEAD-MAN'S SWITCH TRIGGERED: Agent '${record.name}' (${record.id}) is unresponsive for ${Math.round(elapsedMs / 1000)}s.`
            };
            this.publishEvent(deadEvent, true);
          }
        }
      } else if (elapsedMs > ttlDeadline) {
        // Degraded: Missed TTL, within grace period
        if (record.status === 'HEALTHY') {
          const update = this.store.updateStatus(
            record.id,
            'DEGRADED',
            `Missed regular TTL interval (${Math.round(elapsedMs / 1000)}s > ${Math.round(record.ttlMs / 1000)}s)`,
            record
          );
          if (update) {
            const degradedEvent: BeaconEvent = {
              type: 'agent:degraded',
              agentId: update.record.id,
              timestamp: now,
              agent: structuredClone(update.record),
              previousStatus: update.previousStatus,
              reason: `Agent '${record.name}' is DEGRADED. Last seen ${Math.round(elapsedMs / 1000)}s ago (Grace window closing in ${Math.round((deadDeadline - elapsedMs) / 1000)}s).`
            };
            this.publishEvent(degradedEvent, true);
          }
        }
      }
    }
  }

  private publishEvent(event: BeaconEvent, notify: boolean): void {
    // Preserve listener order, `this`, and once wrappers, but give each observer
    // its own copy. EventEmitter.emit would otherwise share a mutable argument.
    for (const channel of [event.type, 'event']) {
      for (const listener of this.rawListeners(channel)) {
        Reflect.apply(listener, this, [structuredClone(event)]);
      }
    }
    if (notify) this.dispatchNotification(event);
  }

  private dispatchNotification(event: BeaconEvent): void {
    for (const notifier of this.notifiers) {
      const notification = structuredClone(event);
      // Fire-and-forget; the detached event is captured before the microtask.
      Promise.resolve()
        .then(() => notifier.notify(notification))
        .catch((err) => {
          this.emit('error', new Error(`Notifier [${notifier.name}] failed on event ${event.type}: ${err instanceof Error ? err.message : String(err)}`));
        });
    }
  }
}
