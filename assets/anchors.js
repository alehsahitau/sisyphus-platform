/* Активный раздел локальной якорной навигации: профиль, настройки, история.
 * Скрипт только читает DOM и выставляет data-active/aria-current: клик по
 * якорю не меняет маршрут и не требует websocket-раунда. */
(function () {
  var NAV_SELECTOR = '[data-anchor-nav]';
  var SCROLLER_SELECTOR = '[data-workspace-scroll]';
  var links = [];
  var scheduled = false;
  var boundScroller = null;

  function bindScroller() {
    var scroller = document.querySelector(SCROLLER_SELECTOR);
    if (scroller === boundScroller) return;
    if (boundScroller) boundScroller.removeEventListener('scroll', pick);
    boundScroller = scroller;
    if (boundScroller) boundScroller.addEventListener('scroll', pick, { passive: true });
  }

  function collect() {
    links = [];
    document.querySelectorAll(NAV_SELECTOR).forEach(function (nav) {
      nav.querySelectorAll('a[href^="#"]').forEach(function (link) {
        var raw = link.getAttribute('href') || '';
        if (raw.length < 2) return;
        var id = raw.slice(1);
        try {
          id = decodeURIComponent(id);
        } catch (_error) {
          /* некорректный escape оставляем как есть */
        }
        var target = id ? document.getElementById(id) : null;
        if (target) links.push({ link: link, target: target });
      });
    });
  }

  function setActive(activeLink) {
    document.querySelectorAll(NAV_SELECTOR + ' a[data-active]').forEach(function (link) {
      if (link !== activeLink) {
        link.setAttribute('data-active', 'false');
        link.removeAttribute('aria-current');
      }
    });
    if (!activeLink) return;
    activeLink.setAttribute('data-active', 'true');
    activeLink.setAttribute('aria-current', 'location');
  }

  function pick() {
    if (!links.length) collect();
    if (!links.length) {
      setActive(null);
      return;
    }
    var current = null;
    for (var i = 0; i < links.length; i += 1) {
      if (links[i].target.getBoundingClientRect().top <= 140) current = links[i].link;
    }
    if (!current) {
      var hash = '';
      try {
        hash = decodeURIComponent((window.location.hash || '').slice(1));
      } catch (_error) {
        hash = '';
      }
      if (hash) {
        var exact = links.find(function (item) {
          return item.link.getAttribute('href') === '#' + hash;
        });
        if (exact) current = exact.link;
      }
    }
    setActive(current);
  }

  function refresh() {
    if (scheduled) return;
    scheduled = true;
    window.requestAnimationFrame(function () {
      scheduled = false;
      collect();
      bindScroller();
      pick();
    });
  }

  window.addEventListener('scroll', pick, { passive: true });
  document.addEventListener('scroll', pick, { passive: true, capture: true });
  window.addEventListener('hashchange', refresh);
  document.addEventListener('click', function (event) {
    var node = event.target;
    if (!node || !node.closest) return;
    var anchor = node.closest(NAV_SELECTOR + ' a[href^="#"]');
    if (!anchor) return;
    setActive(anchor);
    window.setTimeout(refresh, 0);
  });

  if (document.body) {
    var observer = new MutationObserver(refresh);
    observer.observe(document.body, { childList: true, subtree: true });
  }
  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', refresh);
  } else {
    refresh();
  }
})();
