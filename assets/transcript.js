/**
 * Лента чата: прижатие к низу, DOM-сглаживание хвоста ответа и копирование.
 *
 * Правило прокрутки: пока пользователь у нижней границы, новые сообщения и шаги
 * остаются видимыми; как только он отлистал вверх — автоскролл замолкает, иначе
 * чтение истории выдёргивается вниз на каждой дельте. Возврат к низу (или новый
 * ввод) снова включает прижатие.
 *
 * Сглаживание — только DOM и только `requestAnimationFrame`: сервер пишет
 * дельту пачками, React приносит полный текст, а скрипт показывает префикс и
 * дописывает остаток по кадрам, меняя лишь `nodeValue` текстовых узлов.
 * Структура markdown не пересобирается, состояние живёт на конкретном пузыре
 * `[data-streaming="true"]`, а `prefers-reduced-motion` отключает сглаживание.
 *
 * Копирование читает полный текст: на один такт маска снимается (`restore`),
 * текст берётся из DOM и префикс возвращается (`paint`) в том же задании.
 *
 * Контейнер принадлежит `rx.auto_scroll`: он держит базовое прижатие и свой
 * `ResizeObserver`, который пересоздаётся на каждый рендер. Поэтому здесь нет
 * своего наблюдателя за высотой: листенер `scroll` вешается один раз на каждый
 * узел `[data-transcript="true"]` (основной чат и виджет поддержки) и
 * снимается при его замене; явное действие адресуется поверхности через
 * `[data-chat-surface]`.
 */
(() => {
  const TRANSCRIPT = '[data-transcript="true"]';
  const STREAMING_TEXT = '[data-message="assistant"][data-streaming="true"] [data-message-text]';
  const STICK_THRESHOLD_PX = 48;
  const COPIED_MARK_MS = 1500;

  // Ощущения сглаживания, а не метрики: скорость оценивается по приростам,
  // держится в разумных пределах и догоняет накопленное отставание.
  const RATE_MIN = 40;
  const RATE_MAX = 900;
  const RATE_GAIN = 0.35;
  const RATE_WINDOW_S = 0.12;
  const BUFFER_MS = 220;
  const CATCHUP_S = 0.8;
  const MAX_CATCHUP_FACTOR = 4;
  const MAX_FRAME_S = 0.05;

  const reducedMotion = window.matchMedia('(prefers-reduced-motion: reduce)');
  // Полный текст на текстовый узел: React приносит его целиком, в DOM виден префикс.
  const nodeState = new WeakMap();
  // Лент может быть две одновременно (основной чат и виджет поддержки):
  // состояние скролла хранится на каждую ленту, а не на первую в документе.
  let transcripts = [];
  const transcriptStates = new WeakMap();
  let frame = 0;
  let streamNodes = [];
  let streamFrame = 0;
  // Собственная запись в `nodeValue` не должна возвращаться наблюдателем как
  // внешняя мутация и заново запускать маску.
  const selfWrites = new WeakMap();
  let rate = 0;
  let sampleAt = 0;
  let sampleTotal = 0;
  let frameAt = 0;

  function distanceToBottom(element) {
    return element.scrollHeight - element.scrollTop - element.clientHeight;
  }

  // Кнопка «Вниз» включается атрибутом, а не отдельным рендером: CSS-сосед
  // показывает её, пока лента откреплена от низа.
  function setUnpinned(transcript, unpinned) {
    if (!transcript) return;
    if (unpinned) transcript.setAttribute('data-unpinned', 'true');
    else transcript.removeAttribute('data-unpinned');
  }

  function jumpToBottom(transcript) {
    if (!transcript) return;
    const state = transcriptStates.get(transcript);
    const height = transcript.scrollHeight;
    if (state) state.lastScrollHeight = height;
    transcript.scrollTop = height;
  }

  // Явное действие пользователя (отправка реплики) прокручивается плавно;
  // при `prefers-reduced-motion` переход мгновенный — так же, как у потока.
  function glideToBottom(transcript) {
    if (!transcript) return;
    if (reducedMotion.matches) {
      jumpToBottom(transcript);
      return;
    }
    // Следующая мутация должна снова подхватить прижатие: плавный переход
    // не обновляет высоту синхронно.
    const state = transcriptStates.get(transcript);
    if (state) state.lastScrollHeight = 0;
    transcript.scrollTo({top: transcript.scrollHeight, behavior: 'smooth'});
  }

  // Лента нужной поверхности: поле/кнопка виджета поддержки скроллит только
  // свой виджет, а не первый `[data-transcript]` в документе.
  function transcriptFor(node) {
    const surface =
      node && typeof node.closest === 'function' ? node.closest('[data-chat-surface]') : null;
    if (surface) return surface.querySelector(TRANSCRIPT);
    return transcripts[0] || document.querySelector(TRANSCRIPT);
  }

  // Явное действие может прийти раньше гидратации ленты или после смены раздела,
  // когда прошлый узел уже отцеплен: сначала подхватываем текущие, затем крутим.
  function pinAndGlide(target) {
    sync();
    const transcript = transcriptFor(target);
    if (!transcript) return;
    const state = transcriptStates.get(transcript);
    if (state) state.pinned = true;
    setUnpinned(transcript, false);
    glideToBottom(transcript);
  }

  function follow() {
    for (const transcript of transcripts) {
      const state = transcriptStates.get(transcript);
      if (!state || !state.pinned) continue;
      // Прокрутка только при реальном росте: иначе каждый кадр двигал бы ленту.
      if (transcript.scrollHeight === state.lastScrollHeight) continue;
      jumpToBottom(transcript);
    }
  }

  function isOwnWrite(record) {
    if (record.type !== 'characterData') return false;
    const expected = selfWrites.get(record.target);
    return expected !== undefined && expected === record.target.nodeValue;
  }

  function containsTranscript(node) {
    if (!node || node.nodeType !== 1) return false;
    return node.matches(TRANSCRIPT) || !!node.querySelector(TRANSCRIPT);
  }

  function insideTranscript(node) {
    if (!node) return false;
    return transcripts.some((transcript) => transcript === node || transcript.contains(node));
  }

  function isRelevant(record) {
    if (record.type === 'characterData') return !isOwnWrite(record) && insideTranscript(record.target);
    if (record.type === 'attributes') {
      return insideTranscript(record.target) || (record.target.nodeType === 1 && record.target.matches(TRANSCRIPT));
    }
    if (record.type === 'childList') {
      if (insideTranscript(record.target)) return true;
      for (const node of record.addedNodes) if (containsTranscript(node)) return true;
      for (const node of record.removedNodes) if (containsTranscript(node)) return true;
    }
    return false;
  }

  function schedule(records) {
    // Наблюдатель видит весь документ, но реагирует только на ленту: чужие
    // мутации и собственная запись `nodeValue` не должны планировать кадр.
    let relevant = false;
    for (const record of records || []) {
      if (isRelevant(record)) {
        relevant = true;
        break;
      }
    }
    if (!relevant) return;
    if (streamNodes.length && transcriptIdle()) flush();
    maskStreaming();
    if (frame) return;
    frame = window.requestAnimationFrame(() => {
      frame = 0;
      sync();
      follow();
    });
  }

  // Кнопка копирования fenced-кода не берёт i18n-подпись из карты компонентов:
  // карта markdown строится внутри рендера, а хук состояния там ломает порядок
  // хуков React. Подпись берём у действия копирования ответа в том же сообщении.
  function syncCodeCopyLabels() {
    for (const button of document.querySelectorAll('[data-code-copy="true"]')) {
      const message = button.closest('[data-message]');
      const action = message ? message.querySelector('[data-answer-action="copy"]') : null;
      const label = action ? action.getAttribute('aria-label') : '';
      if (label && button.getAttribute('aria-label') !== label) {
        button.setAttribute('aria-label', label);
      }
    }
  }

  function sync() {
    const next = Array.from(document.querySelectorAll(TRANSCRIPT));
    for (const transcript of transcripts) {
      if (!next.includes(transcript)) transcript.removeEventListener('scroll', onScroll);
    }
    transcripts = next;
    for (const transcript of transcripts) {
      if (transcriptStates.has(transcript)) continue;
      transcriptStates.set(transcript, {pinned: true, lastScrollHeight: 0});
      transcript.addEventListener('scroll', onScroll, {passive: true});
      setUnpinned(transcript, false);
      jumpToBottom(transcript);
    }
    syncCodeCopyLabels();
  }

  function onScroll(event) {
    const transcript = event.currentTarget;
    const state = transcriptStates.get(transcript);
    if (!state) return;
    const pinned = distanceToBottom(transcript) <= STICK_THRESHOLD_PX;
    state.pinned = pinned;
    setUnpinned(transcript, !pinned);
  }

  function transcriptIdle() {
    // Ленты без узла ещё не смонтированы: сглаживать нечего.
    return transcripts.every((transcript) => transcript.getAttribute('aria-busy') !== 'true');
  }

  function textNodes(root) {
    const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
    const nodes = [];
    for (let node = walker.nextNode(); node; node = walker.nextNode()) {
      if (node.nodeValue) nodes.push(node);
    }
    return nodes;
  }

  function fullLength(node) {
    const state = nodeState.get(node);
    return state ? state.full.length : 0;
  }

  function shownLength(node) {
    const state = nodeState.get(node);
    return state ? state.shown : 0;
  }

  function total(nodes, measure) {
    let value = 0;
    for (const node of nodes) value += measure(node);
    return value;
  }

  // Внешняя запись (React) приносит полный текст: запоминаем его, а видимый
  // префикс оставляем прежним. Новый узел показывается целиком, чтобы пузырь
  // не появлялся пустым и не мигал при первом рендере.
  function capture(root) {
    const nodes = textNodes(root);
    for (const node of nodes) {
      const value = node.nodeValue;
      const state = nodeState.get(node);
      if (!state) {
        nodeState.set(node, {full: value, shown: value.length});
        continue;
      }
      // Наш собственный префикс — не новый полный текст: иначе посторонняя
      // мутация в ленте обрезала бы уже полученный, но ещё не показанный хвост.
      if (value === state.full.slice(0, state.shown)) continue;
      state.full = value;
      if (state.shown > value.length) state.shown = value.length;
    }
    return nodes;
  }

  function write(node, value) {
    if (node.nodeValue === value) return;
    selfWrites.set(node, value);
    node.nodeValue = value;
    // Observer-callback этой мутации идёт раньше microtask'а и увидит метку;
    // затем метка снимается, чтобы старая запись не гасила внешнее изменение.
    queueMicrotask(() => {
      if (selfWrites.get(node) === value) selfWrites.delete(node);
    });
  }

  // Показать префикс заданной длины, не меняя структуру DOM. Идемпотентно:
  // та же длина не порождает записи и не дёргает наблюдатель.
  function paint(nodes, limit) {
    let remaining = limit;
    for (const node of nodes) {
      const state = nodeState.get(node);
      if (!state) continue;
      const take = Math.max(0, Math.min(state.full.length, remaining));
      state.shown = take;
      remaining -= take;
      write(node, state.full.slice(0, take));
    }
  }

  // Полный текст на один такт: копирование и чтение не должны зависеть от маски.
  function restore(nodes) {
    for (const node of nodes) {
      const state = nodeState.get(node);
      if (state) write(node, state.full);
    }
  }

  function resetSampling(now) {
    sampleAt = now || 0;
    sampleTotal = total(streamNodes, fullLength);
    rate = 0;
    frameAt = 0;
  }

  function updateRate(now, full) {
    if (!sampleAt) {
      sampleAt = now;
      sampleTotal = full;
      return;
    }
    const elapsed = (now - sampleAt) / 1000;
    if (elapsed < RATE_WINDOW_S) return;
    const growth = Math.max(0, full - sampleTotal);
    // Долгая пауза — не медленная запись: окно начинается заново, оценка
    // темпа остаётся прежней.
    if (growth > 0 && elapsed <= CATCHUP_S) {
      const instant = growth / elapsed;
      rate = rate ? rate * (1 - RATE_GAIN) + instant * RATE_GAIN : instant;
      rate = Math.min(RATE_MAX, Math.max(RATE_MIN, rate));
    }
    sampleAt = now;
    sampleTotal = full;
  }

  function maskStreaming() {
    if (reducedMotion.matches) {
      flush();
      return;
    }
    const bodies = document.querySelectorAll(STREAMING_TEXT);
    if (!bodies.length) {
      flush();
      return;
    }
    let nodes = [];
    for (const body of bodies) nodes = nodes.concat(capture(body));
    const restarted =
      streamNodes.length !== nodes.length || streamNodes.some((node, index) => node !== nodes[index]);
    streamNodes = nodes;
    if (restarted) resetSampling(window.performance.now());
    paint(nodes, total(nodes, shownLength));
    scheduleStream();
  }

  function scheduleStream() {
    if (streamFrame) return;
    if (!streamNodes.length) return;
    if (total(streamNodes, fullLength) <= total(streamNodes, shownLength)) return;
    streamFrame = window.requestAnimationFrame(tick);
  }

  function tick(now) {
    streamFrame = 0;
    if (reducedMotion.matches) {
      flush();
      return;
    }
    if (!document.querySelector(STREAMING_TEXT)) {
      flush();
      return;
    }
    const full = total(streamNodes, fullLength);
    const shown = total(streamNodes, shownLength);
    updateRate(now, full);
    const dt = frameAt ? Math.min(MAX_FRAME_S, Math.max(0, now - frameAt) / 1000) : MAX_FRAME_S;
    frameAt = now;
    const backlog = full - shown;
    if (backlog <= 0) return;
    // Буфер гасит пачки опроса, а накопленное сверх него догоняется быстрее.
    const keep = rate * (BUFFER_MS / 1000);
    const surplus = backlog - keep;
    const cap = Math.max(RATE_MIN, rate) * MAX_CATCHUP_FACTOR;
    const speed = Math.min(surplus > 0 ? rate + surplus / CATCHUP_S : rate, cap);
    const advance = Math.max(1, speed * dt);
    paint(streamNodes, Math.min(full, shown + advance));
    follow();
    if (shown + advance < full) scheduleStream();
  }

  // Терминал, отмена, уход со страницы или reduced-motion: показать всё сразу.
  // Если React уже записал финальный текст, он авторитетнее нашего буфера.
  function flush() {
    if (streamFrame) {
      window.cancelAnimationFrame(streamFrame);
      streamFrame = 0;
    }
    if (!streamNodes.length) return;
    for (const node of streamNodes) {
      const state = nodeState.get(node);
      if (!state) continue;
      const visible = state.full.slice(0, state.shown);
      if (node.nodeValue === visible) write(node, state.full);
      state.shown = (node.nodeValue || '').length;
    }
    streamNodes = [];
    resetSampling(0);
  }

  function copyText(text) {
    if (navigator.clipboard && window.isSecureContext) {
      return navigator.clipboard.writeText(text).then(
        () => true,
        (error) => copyTextFallback(text, error),
      );
    }
    return Promise.resolve(copyTextFallback(text));
  }

  function copyTextFallback(text, error) {
    if (error) console.warn('clipboard: запись недоступна, используем fallback');
    const area = document.createElement('textarea');
    area.value = text;
    area.setAttribute('readonly', '');
    area.style.position = 'fixed';
    area.style.opacity = '0';
    document.body.appendChild(area);
    area.select();
    let copied = false;
    try {
      copied = document.execCommand('copy');
    } catch (fallbackError) {
      console.warn('clipboard: копирование не выполнено');
    }
    area.remove();
    return copied;
  }

  function answerText(button) {
    const bubble = button.closest('[data-message]');
    const body = bubble ? bubble.querySelector('[data-message-text]') : null;
    if (!body) return '';
    const nodes = textNodes(body);
    // restore → чтение → paint в одном задании: полный текст копируется без
    // видимого скачка, потому что рендер происходит после возврата префикса.
    restore(nodes);
    const text = body.innerText.trim();
    paint(nodes, total(nodes, shownLength));
    return text;
  }

  // Повторное копирование на той же кнопке перезапускает отметку: прежний
  // таймер снял бы её раньше нового. Идентификатор живёт на узле кнопки.
  function markCopied(node, copied) {
    node.setAttribute('data-copied', copied ? 'true' : 'false');
    // Подпись «Скопировано» приходит из каталога i18n (`data-copied-label`):
    // нативный title заменяет подсказку на время отметки, не читая локаль.
    const copiedLabel = node.getAttribute('data-copied-label');
    if (copied && copiedLabel) node.setAttribute('title', copiedLabel);
    window.clearTimeout(node.copyResetTimer);
    node.copyResetTimer = window.setTimeout(() => {
      node.removeAttribute('data-copied');
      node.removeAttribute('title');
    }, COPIED_MARK_MS);
  }

  document.addEventListener('keydown', (event) => {
    if (event.key !== 'Enter' || event.shiftKey) return;
    if (event.target instanceof Element && event.target.closest('[data-chat-input]')) {
      pinAndGlide(event.target);
    }
  }, true);

  document.addEventListener('click', (event) => {
    const target = event.target instanceof Element ? event.target : null;
    if (!target) return;
    if (target.closest('[data-action="send"], [data-action="queue"]')) {
      pinAndGlide(target);
    }

    const bottom = target.closest('[data-transcript-action="bottom"]');
    if (bottom) {
      event.preventDefault();
      pinAndGlide(bottom);
      return;
    }

    const copy = target.closest('[data-answer-action="copy"]');
    if (!copy) return;
    const text = answerText(copy);
    if (!text) return;
    copyText(text).then((copied) => {
      markCopied(copy, copied);
    });
  }, true);

  reducedMotion.addEventListener('change', (event) => {
    if (event.matches) flush();
  });
  window.addEventListener('pagehide', flush);

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', sync, {once: true});
  } else {
    sync();
  }
  new MutationObserver(schedule).observe(document.documentElement, {
    childList: true,
    subtree: true,
    characterData: true,
    attributes: true,
    attributeFilter: ['data-streaming', 'aria-busy', 'aria-label'],
  });
  // `sync` находит ленту и после замены маршрута; наблюдатель вызывается
  // только на значимых изменениях самой ленты, а не на каждом рендере.
})();
