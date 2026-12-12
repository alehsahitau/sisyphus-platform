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
  // Предел записи приходит из `speech.max_audio_seconds`: дольше сервер
  // отклонит запись, и пользователь потеряет уже сказанное. Значение по
  // умолчанию нужно только при отсутствии атрибута.
  const DEFAULT_MAX_SECONDS = 120;
  const STATUS_CLEAR_MS = 4000;

  let recorder = null;
  let chunks = [];
  let stream = null;
  let timer = 0;
  let clearTimer = 0;

  const button = () => document.querySelector(BUTTON);

  function label(node, name) {
    return (node && node.getAttribute(name)) || '';
  }

  function setStatus(text) {
    const node = document.querySelector(STATUS);
    if (!node) return;
    window.clearTimeout(clearTimer);
    node.textContent = text || '';
    node.style.display = text ? 'inline' : 'none';
    if (text) {
      clearTimer = window.setTimeout(() => {
        node.textContent = '';
        node.style.display = 'none';
      }, STATUS_CLEAR_MS);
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

  function insertText(text) {
    const field = document.querySelector(FIELD);
    if (!field) return;
    const start = field.selectionStart ?? field.value.length;
    const before = field.value.slice(0, start);
    const after = field.value.slice(field.selectionEnd ?? start);
    const spacer = before && !/\s$/.test(before) ? ' ' : '';
    field.value = `${before}${spacer}${text}${after}`;
    // React обновляет состояние по событию `input`: без него текст остался бы
    // только в DOM и пропал при следующем рендере.
    field.dispatchEvent(new Event('input', {bubbles: true}));
    field.focus();
    const caret = start + spacer.length + text.length;
    field.setSelectionRange(caret, caret);
  }

  async function upload(blob, node) {
    setStatus(label(node, 'data-mic-transcribing'));
    try {
      const response = await fetch('/api/transcribe', {
        method: 'POST',
        headers: {[CSRF_HEADER]: '1', 'Content-Type': blob.type || 'audio/webm'},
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
        setStatus(
          payload.code === 'speech_unavailable'
            ? label(node, 'data-mic-unavailable')
            : label(node, 'data-mic-failed'),
        );
        return;
      }
      insertText(String(payload.text || '').trim());
      setStatus('');
    } catch (error) {
      setStatus(label(node, 'data-mic-failed'));
    }
  }

  function stopRecording() {
    if (!recorder) return;
    if (recorder.state !== 'inactive') recorder.stop();
  }

  function startRecording(node) {
    if (!navigator.mediaDevices || typeof window.MediaRecorder === 'undefined') {
      setStatus(label(node, 'data-mic-unavailable'));
      return;
    }
    navigator.mediaDevices
      .getUserMedia({audio: true})
      .then((media) => {
        stream = media;
        const type = window.MediaRecorder.isTypeSupported('audio/webm;codecs=opus')
          ? 'audio/webm;codecs=opus'
          : '';
        recorder = new window.MediaRecorder(media, type ? {mimeType: type} : undefined);
        chunks = [];
        recorder.addEventListener('dataavailable', (event) => {
          if (event.data && event.data.size > 0) chunks.push(event.data);
        });
        recorder.addEventListener('stop', () => {
          const type = recorder.mimeType || 'audio/webm';
          const blob = new Blob(chunks, {type});
          chunks = [];
          paintRecording(false, node);
          release();
          if (blob.size > 0) upload(blob, node);
        });
        recorder.start();
        paintRecording(true, node);
        setStatus(label(node, 'data-mic-recording'));
        const limit = Number.parseInt(node.getAttribute('data-mic-max-seconds') || '', 10);
        timer = window.setTimeout(stopRecording, (Number.isFinite(limit) ? limit : DEFAULT_MAX_SECONDS) * 1000);
      })
      .catch((error) => {
        const denied = error && (error.name === 'NotAllowedError' || error.name === 'SecurityError');
        setStatus(label(node, denied ? 'data-mic-denied' : 'data-mic-unavailable'));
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
    if (recorder && recorder.state !== 'inactive') recorder.stop();
    release();
  });
})();
