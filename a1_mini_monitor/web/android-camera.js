(() => {
  const image = document.getElementById('androidCameraImage');
  const form = document.getElementById('androidCameraSettings');

  if (image) {
    const tile = document.getElementById('androidCameraTile');
    const status = document.getElementById('androidCameraStatus');
    const setup = document.getElementById('androidSetup');
    let frameUrl;
    function show(text, frame) {
      if (status.textContent !== text) status.textContent = text;
      if (frameUrl) URL.revokeObjectURL(frameUrl);
      frameUrl = frame ? URL.createObjectURL(frame) : null;
      if (frameUrl) image.src = frameUrl;
      else image.removeAttribute('src');
      image.hidden = !frameUrl;
    }
    async function refresh() {
      try {
        if (document.hidden) return;
        const response = await fetch('./android-camera.jpg', {cache: 'no-store', signal: AbortSignal.timeout(5000)});
        if (document.hidden) return;
        tile.dataset.configured = String(response.status !== 404);
        if (setup) setup.hidden = response.status !== 404;
        if (response.status === 200) {
          const frame = await response.blob();
          if (!document.hidden) show('受信中', frame);
        }
        else if (response.status === 404) show('未設定');
        else if (response.status === 202) show('Androidカメラに接続中…');
        else show('映像を取得できません。再接続中…');
      } catch {
        show('映像を取得できません。再接続中…');
      } finally {
        setTimeout(refresh, 2000);
      }
    }
    document.addEventListener('visibilitychange', () => {
      if (document.hidden) show('映像の更新を休止中です。');
    });
    refresh();
  }

  if (form) {
    const path = '/android-camera/settings';
    const input = document.getElementById('androidCameraUrl');
    const button = document.getElementById('saveAndroidCamera');
    const status = document.getElementById('androidCameraSettingsStatus');
    async function update(options) {
      input.disabled = button.disabled = true;
      try {
        const response = await fetch('.' + path, options);
        const settings = await response.json();
        if (!response.ok) throw Error(settings.error || 'Androidカメラ設定を更新できません。');
        input.value = settings.url;
        status.textContent = options ? (settings.url ? '保存しました。' : '設定を解除しました。') : '';
      } catch (error) {
        status.textContent = error.message;
      } finally {
        input.disabled = button.disabled = false;
      }
    }
    form.onsubmit = event => {
      event.preventDefault();
      update({method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({url: input.value})});
    };
    update();
  }
})();
