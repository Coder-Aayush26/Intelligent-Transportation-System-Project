import { apiFetch } from '../api/client.js';

const DB_NAME = 'its-offline-queue';
const DB_VERSION = 1;
const STORE_NAME = 'pendingReports';

export const OFFLINE_QUEUE_EVENT = 'its-offline-queue-updated';

const memoryFallbackQueue = [];
let activeFlushPromise = null;

function hasIndexedDb() {
  return typeof indexedDB !== 'undefined';
}

function openQueueDb() {
  return new Promise((resolve, reject) => {
    if (!hasIndexedDb()) {
      reject(new Error('IndexedDB unavailable'));
      return;
    }
    const req = indexedDB.open(DB_NAME, DB_VERSION);
    req.onupgradeneeded = () => {
      const db = req.result;
      if (!db.objectStoreNames.contains(STORE_NAME)) {
        db.createObjectStore(STORE_NAME, { keyPath: 'id' });
      }
    };
    req.onsuccess = () => resolve(req.result);
    req.onerror = () => reject(req.error || new Error('Failed to open offline queue database'));
  });
}

function notifyQueueUpdated(count) {
  if (typeof window !== 'undefined' && typeof window.dispatchEvent === 'function') {
    try {
      window.dispatchEvent(new CustomEvent(OFFLINE_QUEUE_EVENT, { detail: { count } }));
    } catch {
      // Ignore event dispatch failures in restricted contexts
    }
  }
}

async function requestBackgroundSync() {
  if (typeof navigator === 'undefined' || !('serviceWorker' in navigator)) return;
  try {
    const reg = await navigator.serviceWorker.ready;
    if (reg && 'sync' in reg) {
      await reg.sync.register('its-sync-reports');
    }
  } catch {
    // Background Sync unsupported or denied; window 'online' listener handles flushing
  }
}

/**
 * Determine whether a failed report submission should be queued offline for retry
 * rather than surfaced as a permanent validation/policy rejection.
 */
export function isRetryableOfflineError(err) {
  if (typeof navigator !== 'undefined' && navigator.onLine === false) {
    return true;
  }
  if (!err) return false;
  if (err.isNetworkError) return true;
  if (typeof err.status === 'number') {
    if (err.status >= 400 && err.status < 500 && err.status !== 408 && err.status !== 429) {
      return false;
    }
    if (err.status === 502 || err.status === 503 || err.status === 504 || err.status === 408) {
      return true;
    }
  }
  const msg = String(err.message || err);
  if (err.name === 'TypeError' && /fetch|network|load/i.test(msg)) {
    return true;
  }
  return /failed to fetch|network|unable to connect|offline|timeout|waking up/i.test(msg);
}

/**
 * Persist a pending incident report payload to IndexedDB until connectivity returns.
 */
export async function enqueueOfflineReport(payload, meta = {}) {
  const item = {
    id: `offline-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`,
    payload,
    meta: {
      location: payload?.location || '',
      category: payload?.category || '',
      severity: payload?.severity || 'Medium',
      queuedAt: new Date().toISOString(),
      ...meta,
    },
    attempts: 0,
    createdAt: Date.now(),
  };

  if (!hasIndexedDb()) {
    memoryFallbackQueue.push(item);
    notifyQueueUpdated(memoryFallbackQueue.length);
    return item;
  }

  const db = await openQueueDb();
  try {
    await new Promise((resolve, reject) => {
      const tx = db.transaction(STORE_NAME, 'readwrite');
      tx.objectStore(STORE_NAME).put(item);
      tx.oncomplete = () => resolve();
      tx.onerror = () => reject(tx.error);
    });
  } finally {
    db.close();
  }

  const pending = await getPendingOfflineReports();
  notifyQueueUpdated(pending.length);
  await requestBackgroundSync();
  return item;
}

/**
 * Retrieve all queued offline reports sorted oldest-first.
 */
export async function getPendingOfflineReports() {
  if (!hasIndexedDb()) {
    return [...memoryFallbackQueue].sort((a, b) => a.createdAt - b.createdAt);
  }

  try {
    const db = await openQueueDb();
    try {
      const items = await new Promise((resolve, reject) => {
        const tx = db.transaction(STORE_NAME, 'readonly');
        const req = tx.objectStore(STORE_NAME).getAll();
        req.onsuccess = () => resolve(Array.isArray(req.result) ? req.result : []);
        req.onerror = () => reject(req.error);
      });
      return items.sort((a, b) => (a.createdAt || 0) - (b.createdAt || 0));
    } finally {
      db.close();
    }
  } catch {
    return [...memoryFallbackQueue].sort((a, b) => a.createdAt - b.createdAt);
  }
}

/**
 * Delete a single queued report after successful upload or permanent rejection.
 */
export async function removeOfflineReport(id) {
  if (!hasIndexedDb()) {
    const idx = memoryFallbackQueue.findIndex((item) => item.id === id);
    if (idx >= 0) memoryFallbackQueue.splice(idx, 1);
    notifyQueueUpdated(memoryFallbackQueue.length);
    return;
  }

  const db = await openQueueDb();
  try {
    await new Promise((resolve, reject) => {
      const tx = db.transaction(STORE_NAME, 'readwrite');
      tx.objectStore(STORE_NAME).delete(id);
      tx.oncomplete = () => resolve();
      tx.onerror = () => reject(tx.error);
    });
  } finally {
    db.close();
  }

  const pending = await getPendingOfflineReports();
  notifyQueueUpdated(pending.length);
}

/**
 * Remove all queued offline reports (mostly used in tests / manual reset).
 */
export async function clearOfflineReports() {
  if (!hasIndexedDb()) {
    memoryFallbackQueue.length = 0;
    notifyQueueUpdated(0);
    return;
  }

  const db = await openQueueDb();
  try {
    await new Promise((resolve, reject) => {
      const tx = db.transaction(STORE_NAME, 'readwrite');
      tx.objectStore(STORE_NAME).clear();
      tx.oncomplete = () => resolve();
      tx.onerror = () => reject(tx.error);
    });
  } finally {
    db.close();
  }

  notifyQueueUpdated(0);
}

/**
 * Flush queued incident reports sequentially when connectivity is available.
 * Re-uses an in-flight promise so duplicate triggers don't submit the same report twice.
 */
export async function flushOfflineReports(submitFn = null) {
  if (activeFlushPromise) {
    return activeFlushPromise;
  }

  const sender =
    submitFn ||
    ((payload) =>
      apiFetch('/incidents', {
        method: 'POST',
        body: JSON.stringify(payload),
      }));

  activeFlushPromise = (async () => {
    const pending = await getPendingOfflineReports();
    if (pending.length === 0) {
      return { synced: 0, dropped: 0, remaining: 0 };
    }
    if (typeof navigator !== 'undefined' && navigator.onLine === false) {
      return { synced: 0, dropped: 0, remaining: pending.length };
    }

    let synced = 0;
    let dropped = 0;

    for (const item of pending) {
      try {
        await sender(item.payload, item);
        await removeOfflineReport(item.id);
        synced += 1;
      } catch (err) {
        if (isRetryableOfflineError(err)) {
          // Stop on transient/offline failure so FIFO ordering is preserved
          break;
        }
        // Permanent 4xx validation / moderation rejection — drop to avoid wedging the queue
        await removeOfflineReport(item.id);
        dropped += 1;
      }
    }

    const after = await getPendingOfflineReports();
    notifyQueueUpdated(after.length);
    return { synced, dropped, remaining: after.length };
  })().finally(() => {
    activeFlushPromise = null;
  });

  return activeFlushPromise;
}
