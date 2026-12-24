/**
 * Голосовой ввод: запись с микрофона, распознавание на сервере и вставка текста.
 *
 * Запись живёт в браузере: `MediaRecorder` пишет webm/opus, байты уходят одним
 * POST на `/api/transcribe` и не сохраняются — сервер возвращает только текст.
 * Поэтому здесь нет ни истории записей, ни буфера в localStorage.
 *
 * Текст ставится в поле ввода до отправки: пользователь видит результат,
 * может исправить и только потом отправляет ход. Прямая отправка сделала бы
 * ошибку распознавания необратимой.
 *
 * Подписи и сообщения приходят из разметки (`data-mic-*`): локаль знает
 * каталог i18n, а не этот файл.
 */
(() => {
  const BUTTON = '[data-composer-action="mic"]';
  const FIELD = '[data-chat-input]';
  const STATUS = '[data-mic-status]';
  const CSRF_HEADER = 'x-sisyphus-csrf';
  // Предел записи приходит из `speech.max_audio_seconds` через
  // `data-mic-max-seconds`: без атрибута локальный таймер не ставится, сервер
  // всё равно проверит длительность. Подписи отказов и MIME тоже в разметке.
  const STATUS_CLEAR_MS = 4000;

  let recorder = null;
  let chunks = [];
  let stream = null;
  let timer = 0;
  let starting = false;
  let startToken = 0;

  // Состояние записи общее на страницу, но поле и строка статуса принадлежат
  // композитору нажатой кнопки: у основного чата и виджета поддержки они свои.
  const statusTimers = new WeakMap();

  function label(node, name) {
    return (node && node.getAttribute(name)) || '';
  }

  function composerOf(node) {
    return node && typeof node.closest === 'function' ? node.closest('[data-composer-card]') : null;
  }

  function fieldOf(node) {
    const composer = composerOf(node);
    return composer ? composer.querySelector(FIELD) : document.querySelector(FIELD);
  }

  function statusOf(node) {
    const composer = composerOf(node);
    return composer ? composer.querySelector(STATUS) : document.querySelector(STATUS);
  }

  function setStatus(text, node) {
    const status = statusOf(node);
    if (!status) return;
    window.clearTimeout(statusTimers.get(status));
    status.textContent = text || '';
    status.style.display = text ? 'inline' : 'none';
    if (text) {
      statusTimers.set(
        status,
        window.setTimeout(() => {
          status.textContent = '';
          status.style.display = 'none';
        }, STATUS_CLEAR_MS),
      );
    }
  }

  function paintRecording(active, node) {
    if (!node) return;
    if (active) {
      node.setAttribute('data-recording', 'true');
      node.setAttribute('aria-label', label(node, 'data-mic-stop-label'));
    } else {
      node.removeAttribute('data-recording');
      node.setAttribute('aria-label', label(node, 'data-mic-start-label'));
    }
  }

  function release() {
    if (stream) stream.getTracks().forEach((track) => track.stop());
    stream = null;
    window.clearTimeout(timer);
    timer = 0;
  }

  function setFieldValue(field, value) {
    // React-поле отслеживает значение своим дескриптором: прямая запись
    // `field.value` иногда обходит его, поэтому используем сеттер прототипа.
    const prototypes = [window.HTMLTextAreaElement, window.HTMLInputElement].filter(Boolean);
    const prototype = prototypes.find((ctor) => field instanceof ctor);
    const descriptor = prototype ? Object.getOwnPropertyDescriptor(prototype.prototype, 'value') : null;
    if (descriptor && typeof descriptor.set === 'function') {
      descriptor.set.call(field, value);
      return;
    }
    field.value = value;
  }

  function insertText(text, node) {
    const field = fieldOf(node);
    if (!field) return;
    const start = field.selectionStart ?? field.value.length;
    const before = field.value.slice(0, start);
    const after = field.value.slice(field.selectionEnd ?? start);
    const spacer = before && !/\s$/.test(before) ? ' ' : '';
    setFieldValue(field, `${before}${spacer}${text}${after}`);
    // React обновляет состояние по событию `input`: без него текст остался бы
    // только в DOM и пропал при следующем рендере.
    field.dispatchEvent(new Event('input', {bubbles: true}));
    field.focus();
    const caret = start + spacer.length + text.length;
    field.setSelectionRange(caret, caret);
  }

  async function upload(blob, node) {
    setStatus(label(node, 'data-mic-transcribing'), node);
    try {
      const contentType = blob.type || node.getAttribute('data-mic-fallback-mime') || '';
      const headers = {[CSRF_HEADER]: '1'};
      if (contentType) headers['Content-Type'] = contentType;
      const response = await fetch('/api/transcribe', {
        method: 'POST',
        headers,
        body: blob,
        credentials: 'same-origin',
      });
      let payload = {};
      try {
        payload = await response.json();
      } catch (error) {
        payload = {};
      }
      if (!response.ok || !payload.ok) {
        const attr = node.getAttribute(`data-mic-error-${String(payload.code || '')}`) || 'data-mic-failed';
        setStatus(label(node, attr), node);
        return;
      }
      insertText(String(payload.text || '').trim(), node);
      setStatus('', node);
    } catch (error) {
      setStatus(label(node, 'data-mic-failed'), node);
    }
  }

  function stopRecording() {
    if (!recorder) return;
    if (recorder.state !== 'inactive') recorder.stop();
  }

  function startRecording(node) {
    if (starting) return;
    if (!navigator.mediaDevices || typeof window.MediaRecorder === 'undefined') {
      setStatus(label(node, 'data-mic-unavailable'), node);
      return;
    }
    starting = true;
    const token = ++startToken;
    navigator.mediaDevices
      .getUserMedia({audio: true})
      .then((media) => {
        if (token !== startToken) {
          media.getTracks().forEach((track) => track.stop());
          return;
        }
        stream = media;
        try {
          const preferred = node.getAttribute('data-mic-mime-type') || '';
          const type = preferred && window.MediaRecorder.isTypeSupported(preferred) ? preferred : '';
          const activeRecorder = new window.MediaRecorder(media, type ? {mimeType: type} : undefined);
          recorder = activeRecorder;
          chunks = [];
          activeRecorder.addEventListener('dataavailable', (event) => {
            if (event.data && event.data.size > 0) chunks.push(event.data);
          });
          activeRecorder.addEventListener('stop', () => {
            const mimeType = activeRecorder.mimeType || node.getAttribute('data-mic-fallback-mime') || '';
            const blob = mimeType ? new Blob(chunks, {type: mimeType}) : new Blob(chunks);
            chunks = [];
            paintRecording(false, node);
            release();
            if (blob.size > 0) upload(blob, node);
          });
          activeRecorder.start();
        } catch (error) {
          release();
          recorder = null;
          setStatus(label(node, 'data-mic-unavailable'), node);
          return;
        } finally {
          starting = false;
        }
        paintRecording(true, node);
        setStatus(label(node, 'data-mic-recording'), node);
        const limit = Number.parseInt(node.getAttribute('data-mic-max-seconds') || '', 10);
        if (Number.isFinite(limit) && limit > 0) {
          timer = window.setTimeout(stopRecording, limit * 1000);
        }
      })
      .catch((error) => {
        starting = false;
        release();
        const denied = error && (error.name === 'NotAllowedError' || error.name === 'SecurityError');
        setStatus(label(node, denied ? 'data-mic-denied' : 'data-mic-unavailable'), node);
      });
  }

  document.addEventListener(
    'click',
    (event) => {
      const target = event.target instanceof Element ? event.target.closest(BUTTON) : null;
      if (!target) return;
      // Кнопка внутри формы: без этого клик отправлял бы ход с пустым текстом.
      event.preventDefault();
      if (target.getAttribute('aria-disabled') === 'true') return;
      if (starting) return;
      if (recorder && recorder.state === 'recording') {
        stopRecording();
        return;
      }
      startRecording(target);
    },
    true,
  );

  // Уход со страницы или скрытие вкладки не должны оставлять открытый микрофон.
  window.addEventListener('pagehide', () => {
    startToken += 1;
    starting = false;
    if (recorder && recorder.state !== 'inactive') recorder.stop();
    release();
  });
})();
