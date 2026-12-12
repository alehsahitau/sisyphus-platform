/**
 * Поле ввода растёт вместе с текстом: от одной строки до `data-composer-max-rows`,
 * дальше внутренняя прокрутка. Ручной resize отключён в CSS: иначе пользователь
 * вытесняет ленту чата и договорённость о пределе перестаёт действовать.
 *
 * Высота считается от фактического line-height браузера, а не от rem: кегль
 * поля задаёт Radix, и пересчёт в пикселях здесь единственный, который совпадёт
 * с рендером. Предел в строках приходит из конфигурации атрибутом — один
 * источник правды, а не второй список размеров в этом файле.
 *
 * Значение поля пишет и React (отправка очищает черновик, голосовой ввод
 * дописывает текст), и пользователь. `input` при программной записи не
 * возникает, поэтому сеттер `value` прототипа уведомляет о смене: иначе после
 * отправки поле осталось бы высоким.
 */
(() => {
  const FIELD = 'textarea[data-composer-max-rows]';
  const MAX_ROWS_ATTR = 'data-composer-max-rows';
  const DEFAULT_MAX_ROWS = 5;
  // Док основного чата: его верхняя граница становится нижней границей шторки
  // инспектора. Высота карточки меняется (растёт поле, появляется очередь и
  // ряд действий), поэтому значение публикуется в CSS-переменную на корне.
  // Док виджета поддержки не участвует: шторка ограничивает полосу чата.
  const DOCK = '[data-chat-panel] [data-composer-card][data-composer-dock]';
  const DOCK_OFFSET_VAR = '--sis-composer-offset';

  const observed = new WeakSet();
  let dockObserver = null;
  let dockTarget = null;
  let scheduled = false;

  function fit(field) {
    const rows = Number.parseInt(field.getAttribute(MAX_ROWS_ATTR), 10);
    const maxRows = Number.isFinite(rows) && rows > 0 ? rows : DEFAULT_MAX_ROWS;
    const style = window.getComputedStyle(field);
    const fontSize = Number.parseFloat(style.fontSize) || 14;
    // `line-height: normal` не даёт числа: приближение по кеглю сохраняет
    // порядок шага, а точное значение приходит из темы оформления.
    const lineHeight = Number.parseFloat(style.lineHeight) || Math.round(fontSize * 1.5);
    const padding = (Number.parseFloat(style.paddingTop) || 0) + (Number.parseFloat(style.paddingBottom) || 0);
    const border = (Number.parseFloat(style.borderTopWidth) || 0) + (Number.parseFloat(style.borderBottomWidth) || 0);
    const cap = Math.round(lineHeight * maxRows + padding + border);

    field.style.height = 'auto';
    const needed = Math.round(field.scrollHeight);
    const height = Math.min(needed, cap);
    field.style.height = `${height}px`;
    // Запас в 1 px: округление дробного line-height иначе включает скроллбар
    // на пятой строке, где он ещё не нужен.
    field.style.overflowY = needed > cap + 1 ? 'auto' : 'hidden';
  }

  function attach(field) {
    if (observed.has(field)) return;
    observed.add(field);
    field.addEventListener('input', () => fit(field));
    field.addEventListener('change', () => fit(field));
    fit(field);
  }

  function publishDockOffset() {
    const root = document.documentElement;
    const dock = document.querySelector(DOCK);
    if (!dock) {
      root.style.removeProperty(DOCK_OFFSET_VAR);
      return;
    }
    const top = dock.getBoundingClientRect().top;
    const offset = Math.max(0, Math.round(window.innerHeight - top));
    root.style.setProperty(DOCK_OFFSET_VAR, `${offset}px`);
  }

  function observeDock() {
    const dock = document.querySelector(DOCK);
    if (dock === dockTarget) return;
    // Узел дока переживает смену раздела и появление виджета: старого
    // наблюдателя отпускаем, иначе он держит удалённый узел.
    if (dockObserver) {
      dockObserver.disconnect();
      dockObserver = null;
    }
    dockTarget = dock;
    if (!dock) return;
    // Очередь и растущее поле меняют высоту карточки без события input.
    dockObserver = new ResizeObserver(() => publishDockOffset());
    dockObserver.observe(dock);
  }

  function sync() {
    scheduled = false;
    document.querySelectorAll(FIELD).forEach(attach);
    observeDock();
    publishDockOffset();
  }

  function schedule() {
    if (scheduled) return;
    scheduled = true;
    window.requestAnimationFrame(sync);
  }

  // Программная запись значения: React ставит `value` напрямую, событие не
  // приходит, а высота обязана вернуться к одной строке.
  const descriptor = Object.getOwnPropertyDescriptor(window.HTMLTextAreaElement.prototype, 'value');
  if (descriptor && typeof descriptor.set === 'function') {
    Object.defineProperty(window.HTMLTextAreaElement.prototype, 'value', {
      configurable: true,
      enumerable: descriptor.enumerable,
      get: descriptor.get,
      set(value) {
        descriptor.set.call(this, value);
        if (this.hasAttribute(MAX_ROWS_ATTR)) window.requestAnimationFrame(() => fit(this));
      },
    });
  }

  // Перенос строк зависит от ширины: смена окна меняет и высоту поля.
  let resizeTimer = 0;
  window.addEventListener('resize', () => {
    window.clearTimeout(resizeTimer);
    resizeTimer = window.setTimeout(() => {
      document.querySelectorAll(FIELD).forEach(fit);
      // Высота окна меняет положение дока относительно низа: пересчитываем
      // отступ шторки даже без изменения размера карточки.
      publishDockOffset();
    }, 120);
  });

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', sync, {once: true});
  } else {
    sync();
  }
  // Поле появляется после гидратации и переживает смену раздела: наблюдатель
  // подхватывает новый узел вместо привязки к конкретному рендеру.
  new MutationObserver(schedule).observe(document.documentElement, {childList: true, subtree: true});
})();
