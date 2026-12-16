
export {
  MAX_TASK_IDS,
  RECORDS_CHANGED,
  RECORDS_FALLBACK_MS,
  RECORDS_MIN_INTERVAL_MS,
  RecordsFeed,
  RecordsWatcher,
  changeConcerns,
  pollEvery,
  recordsChangeFrom,
} from "./recordsFeed";
export type { FollowedTasks, RecordsChange, RecordsFeedOptions, RecordsWatcherOptions } from "./recordsFeed";
export { IdleWatch, recordActivity, lastSharedActivity, ACTIVITY_STORAGE_KEY, ACTIVITY_WRITE_MS } from "./idleWatch";
export type { IdleWatchOptions } from "./idleWatch";

/**
 * Generates a random alphanumeric ID.
 * Uses base-36 encoding of a random number, producing IDs like "k7x9n2m".
 */
export const randomId = () => Math.random().toString(36).slice(2);

/**
 * Logs messages to console only in development mode.
 * Can be manually enabled by setting localStorage.setItem('DEBUG_LOG_ENABLED', 'true')
 *
 * @param args - Arguments to pass to console.log
 */
export const debugLog = (...args: any[]) => {
  const manualOverride = localStorage.getItem('DEBUG_LOG_ENABLED');
  if (manualOverride === 'true') {
    // eslint-disable-next-line no-console
    console.log('[DEBUG]', ...args);
    return;
  }
  if (manualOverride === 'false') {
    return;
  }
  
  // Default: only log in development mode
  if ((import.meta as any)?.env?.DEV) {
    // eslint-disable-next-line no-console
    console.log(...args);
  }
};

