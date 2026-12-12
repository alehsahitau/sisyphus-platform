/* Переходы по ссылкам внутри справки.
 *
 * Markdown страниц ссылается на соседние файлы (`02-chat.md`), но у SPA нет
 * маршрутов для файлов документации. Обработчик не знает конкретных имён:
 * он берёт путь открытой страницы из `data-doc-path`, разрешает относительную
 * ссылку и нажимает кнопку оглавления с этим путём. Список страниц остаётся
 * единственным источником истины, поэтому новая страница работает без правок.
 *
 * Контракт с компонентами:
 *   #docs-content             контейнер отрендеренной страницы;
 *   [data-doc-path="a/b.md"]  путь открытой страницы;
 *   [data-doc="a/c.md"]       кнопка оглавления для страницы.
 */
(function () {
  'use strict';

  function resolvePath(current, href) {
    var parts = href.split('/');
    var stack = href.charAt(0) === '/' ? [] : current.split('/').slice(0, -1);
    for (var i = 0; i < parts.length; i++) {
      var part = parts[i];
      if (!part || part === '.') continue;
      if (part === '..') {
        stack.pop();
        continue;
      }
      stack.push(part);
    }
    return stack.join('/');
  }

  document.addEventListener(
    'click',
    function (event) {
      var target = event.target;
      var link = target && target.closest ? target.closest('#docs-content a[href]') : null;
      if (!link) return;
      var href = link.getAttribute('href') || '';
      /* Внешние адреса, якоря и почта остаются обычными ссылками. */
      if (!href || href.charAt(0) === '#' || /^[a-z][a-z0-9+.-]*:/i.test(href)) return;
      var container = document.getElementById('docs-content');
      var current = container && container.getAttribute('data-doc-path');
      if (!current) return;
      event.preventDefault();
      var path = resolvePath(current, href.split('#')[0].split('?')[0]);
      var buttons = document.querySelectorAll('[data-doc]');
      for (var i = 0; i < buttons.length; i++) {
        if (buttons[i].getAttribute('data-doc') === path) {
          buttons[i].click();
          return;
        }
      }
    },
    true
  );
})();
