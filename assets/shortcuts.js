/* Глобальные горячие клавиши Sisyphus.
 *
 * Обработчик живёт в браузере и не отправляет каждый keydown на сервер:
 * действия сводятся к клику по существующей кнопке или фокусу на поле,
 * поэтому состояние остаётся единственным источником истины.
 *
 * Контракт с компонентами — атрибуты:
 *   [data-nav="<section>"]     кнопка раздела;
 *   [data-nav-target]          скрытая SPA-ссылка для раздела без видимого пункта;
 *   [data-nav-href="<url>"]    адрес перехода, если раздел — кнопка меню, а не ссылка;
 *   [data-action="new-chat"]   кнопка нового чата (в разделе «Чат»);
 *   [data-chat-panel="true"]   панель раздела «Чат» — владелец своего композера;
 *   [data-chat-surface]        поверхность диалога: `main` или `support`;
 *   [data-chat-input]          поле ввода сообщения;
 *   [data-approvals="true"]    контейнер карточек подтверждения.
 */
(function () {
  'use strict';

  var SECTIONS = {
    '1': 'today',
    '3': 'history',
    '4': 'chat',
    '6': 'memory',
    '7': 'mcp',
    '8': 'settings'
  };

  /* Действия под Alt и Esc: карта совпадает с реестром workspace/shortcuts.py
   * (контракт-тест сверяет коды и идентификаторы действий). */
  var ACTIONS = {
    KeyN: 'new-chat',
    KeyM: 'focus-prompt',
    KeyD: 'focus-approvals',
    Escape: 'blur'
  };

  function isTyping(element) {
    if (!element) return false;
    var tag = element.tagName;
    return tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT' || element.isContentEditable;
  }

  function click(selector) {
    var element = document.querySelector(selector);
    if (!element) return false;
    element.click();
    return true;
  }

  function navigate(section) {
    // Раздел без видимой ссылки получает скрытый якорь: клик по нему —
    // это SPA-переход React Router, а не полная перезагрузка.
    var target = document.querySelector('[data-nav-target="' + section + '"]');
    if (target) {
      target.click();
      return true;
    }
    var element = document.querySelector('[data-nav="' + section + '"]');
    if (!element) return false;
    // Пункт-кнопка, а не ссылка: переход берём из data-nav-href, потому что
    // клик по самой кнопке открыл бы меню, а не раздел.
    var href = element.getAttribute('data-nav-href');
    if (element.tagName !== 'A' && href) {
      window.location.assign(href);
      return true;
    }
    element.click();
    return true;
  }

  // Бюджет ожидания раздела: SPA-переход укладывается в доли секунды, а
  // бесконечный цикл удерживал бы фокус вопреки действиям пользователя.
  var FOCUS_FRAMES = 90;

  // Тот же бюджет по часам: в скрытой вкладке кадры не идут, и без предела
  // удержание возобновилось бы при возврате пользователя на страницу.
  var FOCUS_BUDGET_MS = 1500;

  // Кадров подряд с фокусом на живом узле: переход может заменить узел уже
  // после первого подтверждения, поэтому одного кадра недостаточно.
  var FOCUS_STABLE_FRAMES = 24;

  function nextFrame(callback) {
    if (typeof window.requestAnimationFrame === 'function') {
      window.requestAnimationFrame(callback);
      return;
    }
    window.setTimeout(callback, 16);
  }

  function isFocusable(element) {
    return Boolean(element) && element.isConnected && !element.disabled && element.getClientRects().length > 0;
  }

  /* Любое действие пользователя прекращает удержание фокуса: иначе возврат
   * фокуса спорил бы с осознанным кликом, переходом по другой клавише или
   * прокруткой страницы. */
  function watchUserInput(stop) {
    window.addEventListener('keydown', stop, true);
    window.addEventListener('pointerdown', stop, true);
    window.addEventListener('wheel', stop, true);
    return function () {
      window.removeEventListener('keydown', stop, true);
      window.removeEventListener('pointerdown', stop, true);
      window.removeEventListener('wheel', stop, true);
    };
  }

  // Активное удержание: новый вызов гасит предыдущий, иначе два цикла по
  // очереди возвращают фокус, а слушатели ввода дублируются.
  var activeFocusHold = null;

  /* Удержать фокус на поле, которое переживает перерисовку раздела.
   *
   * Переход меняет разметку уже после `focus()`: узел уходящего раздела
   * исчезает, и браузер оставляет фокус на `body`. Поэтому фокус проверяется
   * каждый кадр, возвращается на актуальный узел и считается закреплённым
   * только после нескольких стабильных кадров.
   *
   * Returns:
   *   true, если фокус стоит на подключённом видимом узле сразу после вызова.
   */
  function holdFocus(selector, scroll) {
    var frames = FOCUS_FRAMES;
    var deadline = Date.now() + FOCUS_BUDGET_MS;
    var stable = 0;
    var stopped = false;
    var disarm = null;

    function stop() {
      if (stopped) return;
      stopped = true;
      if (disarm) {
        disarm();
        disarm = null;
      }
      if (activeFocusHold === stop) activeFocusHold = null;
    }

    if (activeFocusHold) activeFocusHold();
    activeFocusHold = stop;
    disarm = watchUserInput(stop);

    function tick() {
      if (stopped) return;
      var element = document.querySelector(selector);
      if (isFocusable(element)) {
        if (document.activeElement !== element) {
          element.focus();
          if (scroll && document.activeElement === element) {
            element.scrollIntoView({ block: 'nearest', behavior: 'smooth' });
          }
        }
        stable = document.activeElement === element ? stable + 1 : 0;
      } else {
        stable = 0;
      }
      frames -= 1;
      if (stable >= FOCUS_STABLE_FRAMES || frames <= 0 || Date.now() >= deadline) {
        stop();
        return;
      }
      nextFrame(tick);
    }

    tick();
    var target = document.querySelector(selector);
    return isFocusable(target) && document.activeElement === target;
  }

  var MAIN_INPUT = '[data-chat-surface="main"] [data-chat-input]';
  var MAIN_APPROVALS = '[data-chat-surface="main"] [data-approvals="true"]';

  function mainField() {
    // Виджет поддержки несёт собственный композер: шорткат основного чата
    // не должен фокусировать поле поддержки, если основной экран ещё грузится.
    return document.querySelector(MAIN_INPUT) || document.querySelector('[data-chat-panel] [data-chat-input]');
  }

  function focusComposer() {
    // Ищется последнее отрисованное поле: после Alt+4 это сначала поле
    // «Сегодня», а удержание переносит фокус в композер уже отрисованного чата.
    if (!mainField() && !navigate('chat')) return false;
    return holdFocus(MAIN_INPUT + ', [data-chat-panel] [data-chat-input]', true);
  }

  function focusApprovals() {
    var box = document.querySelector(MAIN_APPROVALS) || document.querySelector('[data-approvals="true"]');
    if (!box) return false;
    box.scrollIntoView({ behavior: 'smooth', block: 'center' });
    var button = box.querySelector('button');
    if (button) button.focus();
    return true;
  }

  /* После смены раздела DOM обновляется через websocket: пробуем несколько раз. */
  function retry(action, attempts) {
    var left = attempts;
    function attempt() {
      if (action() || left-- <= 0) return;
      window.setTimeout(attempt, 100);
    }
    attempt();
  }

  function inChatThen(action) {
    if (navigate('chat')) retry(action, 10);
  }

  /* Раскладка не должна влиять на шорткаты: `event.key` на кириллице даёт
   * «т/ь/в» вместо n/m/d, поэтому буквы и цифры разрешаются по `event.code`
   * (физическая клавиша), а `event.key` остаётся fallback для старых браузеров. */
  function shortcutDigit(event) {
    var key = String(event.key || '');
    if (/^[1-8]$/.test(key)) return key;
    var match = /^(?:Digit|Numpad)([1-8])$/.exec(String(event.code || ''));
    return match ? match[1] : '';
  }

  /* Физическая клавиша (`event.code`) важнее раскладки; `event.key` —
   * fallback для старых браузеров без `code`. */
  function physicalAction(event) {
    var code = String(event.code || '');
    if (ACTIONS[code]) return ACTIONS[code];
    if (code) return '';
    var key = String(event.key || '');
    if (key.length === 1) {
      var byLetter = {n: 'KeyN', m: 'KeyM', d: 'KeyD'};
      var alias = byLetter[key.toLowerCase()];
      return alias ? ACTIONS[alias] : '';
    }
    return ACTIONS[key] || '';
  }

  window.addEventListener('keydown', function (event) {
    if (event.defaultPrevented || event.ctrlKey || event.metaKey || event.isComposing) return;
    // Открытый Radix-диалог владеет клавиатурой: хоткеи не уводят со страницы.
    // Скрытый диалог без отрисованной геометрии не считается открытым.
    var openDialog = document.querySelector('[role="dialog"]');
    if (openDialog && openDialog.getClientRects().length > 0) return;

    if (!event.altKey) {
      if (physicalAction(event) === 'blur' && isTyping(document.activeElement)) {
        document.activeElement.blur();
      }
      return;
    }

    var section = SECTIONS[shortcutDigit(event)];
    if (section) {
      event.preventDefault();
      navigate(section);
      return;
    }

    var action = physicalAction(event);
    if (action === 'new-chat') {
      event.preventDefault();
      inChatThen(function () {
        return click('[data-action="new-chat"]');
      });
      return;
    }
    if (action === 'focus-prompt') {
      event.preventDefault();
      focusComposer();
      return;
    }
    if (action === 'focus-approvals') {
      event.preventDefault();
      if (!focusApprovals()) inChatThen(focusApprovals);
    }
  });


  /* Enter/Space на строке истории: элемент с role="button" должен работать
   * как кнопка. Клик остаётся единственным путём в состояние ChatState. */
  window.addEventListener('keydown', function (event) {
    if (event.defaultPrevented || event.altKey || event.ctrlKey || event.metaKey || event.isComposing) return;
    if (event.key !== 'Enter' && event.key !== ' ') return;
    var target = event.target;
    if (!target || !target.matches || !target.matches('[data-conversation]')) return;
    event.preventDefault();
    target.click();
  });
})();
