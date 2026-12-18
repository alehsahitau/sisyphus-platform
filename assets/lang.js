/* Язык документа следует за языком интерфейса.
 *
 * `<html lang>` задаётся при компиляции и одинаков для всех посетителей: SSR не
 * знает локаль аккаунта. Фактический язык приходит из состояния через
 * `data-locale` и применяется после гидратации, поэтому переключение языка
 * обновляет и атрибут документа, не ломая разметку сервера.
 *
 * Контракт с компонентами:
 *   [data-locale="<code>"]  текущая локаль аккаунта.
 */
(function () {
  'use strict';

  function apply(value) {
    if (value && document.documentElement.getAttribute('lang') !== value) {
      document.documentElement.setAttribute('lang', value);
    }
  }

  function current() {
    var node = document.querySelector('[data-locale]');
    apply(node && node.getAttribute('data-locale'));
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', current);
  } else {
    current();
  }

  var observer = new MutationObserver(current);
  observer.observe(document.documentElement, {
    subtree: true,
    childList: true,
    attributes: true,
    attributeFilter: ['data-locale']
  });
})();
