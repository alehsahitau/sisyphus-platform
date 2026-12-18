/* Схема оформления следует за профилем пользователя.
 *
 * Значения всех палитр уже лежат в CSS (`html[data-sis-palette="<имя>"]`), а
 * состояние отдаёт активную схему атрибутом `data-palette` на корне оболочки.
 * Скрипт переносит её на `<html>` и, если карта схем доступна, переключает
 * Radix-акцент/нейтраль на узлах `.radix-themes` — порталы рендерятся
 * отдельными узлами и без этого остались бы на шкале схемы поставки.
 *
 * До гидратации применяется последний выбор из `localStorage`: сервер не
 * рендерит страницу под конкретного пользователя, и без подсказки был бы
 * виден кадр схемы поставки. Источник истины — профиль: значение из состояния
 * перезаписывает подсказку при каждой загрузке. Кадр до проверки сессии не
 * несёт `data-palette`: иначе схема поставки запомнилась бы как выбор.
 */
(function () {
  'use strict';

  var STORAGE_KEY = 'sis-palette';
  var SOURCE_SELECTOR = '[data-palette]';

  function palettes() {
    return window.__sisPalettes || {};
  }

  function themeNodes() {
    return document.querySelectorAll('.radix-themes');
  }

  function applyAccent(name) {
    var entry = palettes()[name];
    if (!entry) return;
    var nodes = themeNodes();
    for (var i = 0; i < nodes.length; i += 1) {
      if (entry.accent) nodes[i].setAttribute('data-accent-color', entry.accent);
      if (entry.gray) nodes[i].setAttribute('data-gray-color', entry.gray);
    }
  }

  function apply(value) {
    if (!value) return;
    if (document.documentElement.getAttribute('data-sis-palette') !== value) {
      document.documentElement.setAttribute('data-sis-palette', value);
    }
    applyAccent(value);
  }

  function remember(value) {
    try {
      if (localStorage.getItem(STORAGE_KEY) === value) return;
      localStorage.setItem(STORAGE_KEY, value);
    } catch (error) {
      /* приватный режим: подсказка не сохранится, выбор из профиля работает */
    }
  }

  function current() {
    var node = document.querySelector(SOURCE_SELECTOR);
    if (!node) return;
    var value = node.getAttribute('data-palette');
    if (!value) return;
    remember(value);
    apply(value);
  }

  try {
    apply(localStorage.getItem(STORAGE_KEY));
  } catch (error) {
    /* localStorage недоступен — остаётся схема поставки */
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', current);
  } else {
    current();
  }

  var observer = new MutationObserver(current);
  /* `childList` нужен: оболочка появляется новым узлом с уже выставленным
   * `data-palette`, а установка атрибута до вставки не порождает
   * attribute-мутацию. `attributeFilter` отсекает остальные атрибуты. */
  observer.observe(document.documentElement, {
    subtree: true,
    childList: true,
    attributes: true,
    attributeFilter: ['data-palette']
  });

  /* Порталы Radix появляются отдельными узлами `.radix-themes` в `body`:
   * акцент нужно выставить и им, иначе меню и тултипы остаются на старой шкале.
   * Скрипт стоит в `<head>` и исполняется до разбора `body`, поэтому
   * наблюдатель ставится по факту появления корня, а не сразу. */
  function watchPortals() {
    var portals = new MutationObserver(function (records) {
      for (var i = 0; i < records.length; i += 1) {
        if (records[i].addedNodes.length) {
          apply(document.documentElement.getAttribute('data-sis-palette'));
          return;
        }
      }
    });
    portals.observe(document.body, {childList: true});
  }

  if (document.body) {
    watchPortals();
  } else {
    document.addEventListener('DOMContentLoaded', watchPortals);
  }
})();
