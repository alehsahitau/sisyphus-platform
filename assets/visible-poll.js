/**
 * Периодический опрос разделов только при видимой вкладке.
 *
 * `rx.moment` шлёт серверное событие по таймеру независимо от `document.hidden`:
 * свёрнутая вкладка продолжает читать БД и держать сокет занятым. Компоненты
 * оставляют скрытый триггер с `data-visible-poll` и интервалом; скрипт держит
 * таймер только на видимой вкладке, останавливает его при уходе и сразу
 * опрашивает при возврате, чтобы изменения за время отсутствия не ждали
 * следующего интервала.
 */
(() => {
  const TRIGGER = '[data-visible-poll]';
  const timers = new Map();

  function trigger(id) {
    if (document.hidden) return;
    const node = document.querySelector(`${TRIGGER}[data-visible-poll="${id}"]`);
    if (node && typeof node.click === 'function') node.click();
  }

  function clearTimers() {
    for (const timer of timers.values()) window.clearInterval(timer);
    timers.clear();
  }

  function intervals() {
    const found = new Map();
    document.querySelectorAll(TRIGGER).forEach((node) => {
      const id = node.getAttribute('data-visible-poll');
      const ms = Number.parseInt(node.getAttribute('data-poll-interval') || '', 10);
      if (id && Number.isFinite(ms) && ms > 0) found.set(id, ms);
    });
    return found;
  }

  function discover() {
    if (document.hidden) {
      clearTimers();
      return;
    }
    const desired = intervals();
    for (const [id, timer] of timers) {
      if (!desired.has(id)) {
        window.clearInterval(timer);
        timers.delete(id);
      }
    }
    for (const [id, ms] of desired) {
      if (!timers.has(id)) timers.set(id, window.setInterval(() => trigger(id), ms));
    }
  }

  function onVisibility() {
    if (document.hidden) {
      clearTimers();
      return;
    }
    discover();
    for (const id of intervals().keys()) trigger(id);
  }

  function affectsPoll(node) {
    if (!node || node.nodeType !== 1) return false;
    return node.matches(TRIGGER) || !!node.querySelector(TRIGGER);
  }

  function onMutations(records) {
    for (const record of records) {
      for (const node of record.addedNodes) {
        if (affectsPoll(node)) {
          discover();
          return;
        }
      }
      for (const node of record.removedNodes) {
        if (affectsPoll(node)) {
          discover();
          return;
        }
      }
    }
  }

  document.addEventListener('visibilitychange', onVisibility);
  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', discover, {once: true});
  } else {
    discover();
  }
  new MutationObserver(onMutations).observe(document.documentElement, {childList: true, subtree: true});
})();
