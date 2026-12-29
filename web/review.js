// The listening page owns the player and its optional subtitle editor.
const reviewEditor = (() => {
  const panel = $('reviewPanel');
  const el = name => $('rv' + name);
  const fmt = seconds => {
    const t = Math.round(seconds * 1000);
    return Math.floor(t / 60000) + ':' + String(Math.floor(t / 1000) % 60).padStart(2, '0')
      + '.' + String(t % 1000).padStart(3, '0');
  };
  const millis = value => Math.round(value * 1000);
  const ms = value => millis(value) / 1000;
  let doc, index = 0, wordIndex = 0, dirty = false, saving = false, openSeq = 0;
  let flags, reviewed, entries, undo = [];
  let audio, gain, clip, source, frame, request, dragging, playingButton;
  const line = () => doc.lines[index];
  const current = () => line().words[wordIndex];
  const text = row => row.words.map(w => w.word).join('');
  const canDiscard = () => !saving && (!dirty || confirm('校对尚未保存，确定放弃这些改动吗？'));

  function status(message, error = false) {
    el('Status').textContent = message;
    el('Status').classList.toggle('error', error);
  }

  function markDirty() {
    dirty = true;
    el('Save').disabled = false;
    el('Undo').disabled = false;
    status('尚未保存 · 保存后投送将使用新字幕');
  }

  function pause() {
    media?.pause();
    stopClip();
  }

  function stopClip() {
    if (source) {
      source.onended = null;
      source.stop();
      source.disconnect();
      source = null;
    }
    cancelAnimationFrame(frame);
    playingButton?.classList.remove('playing');
    playingButton = null;
    el('Cursor').hidden = true;
    el('Stop').disabled = true;
  }

  // Full-length playback uses the browser's media clock. Only the optional
  // waveform editor requests decoded samples for a short piece of audio.
  const clock = seconds => {
    const t = Math.floor(seconds);
    return Math.floor(t / 60) + ':' + String(t % 60).padStart(2, '0');
  };
  const startOf = n => doc.lines[n].words[0].start;
  const endOf = n => doc.lines[n].words.at(-1).end;
  const seekBar = el('Seek');
  let media, mediaFrame, activeWord, fallback, offset, scrubbing, resumeAfterSeek;
  const position = () => offset + media.currentTime;
  const speed = () => Number(el('Speed').value);
  const loop = () => el('Loop').checked;

  function lineAt(time) {
    let lo = 0, hi = doc.lines.length;
    while (lo + 1 < hi) {
      const mid = (lo + hi) >> 1;
      if (startOf(mid) <= time) lo = mid;
      else hi = mid;
    }
    return lo;
  }

  function mediaMessage(message = '') {
    el('MediaState').hidden = !message;
    el('MediaState').textContent = message;
  }

  function updateDuration() {
    const total = !fallback && Number.isFinite(media.duration) ? media.duration : doc.duration;
    seekBar.max = total || endOf(doc.lines.length - 1);
    el('Duration').textContent = clock(+seekBar.max);
  }

  function showPosition(time) {
    seekBar.value = time;
    const stamp = clock(time);
    if (el('Elapsed').textContent !== stamp) {
      el('Elapsed').textContent = stamp;
      seekBar.setAttribute('aria-valuetext', stamp);
    }
    const wi = line().words.findIndex(w => w.start <= time && time < w.end);
    const word = wi < 0 ? null : entries[index].querySelector('.rv-ja').children[wi];
    if (activeWord !== word) {
      activeWord?.classList.remove('playing');
      word?.classList.add('playing');
      activeWord = word;
    }
  }

  function syncPlayback() {
    if (!media || scrubbing || media.seeking) return;
    const time = position();
    if (loop() && !media.paused && time >= endOf(index)) {
      seek(startOf(index), true);
      return;
    }
    if (!media.paused && !loop() && (time < startOf(index) ||
        (index + 1 < entries.length && time >= startOf(index + 1)))) {
      const n = lineAt(time);
      if (index !== n) select(n, 0, true);
    }
    showPosition(time);
  }

  function showPlaying(playing) {
    const btn = el('Play');
    btn.classList.toggle('playing', playing);
    btn.title = playing ? '暂停' : '播放';
    btn.setAttribute('aria-label', btn.title);
    cancelAnimationFrame(mediaFrame);
    function tick() {
      syncPlayback();
      if (media && !media.paused) mediaFrame = requestAnimationFrame(tick);
    }
    if (playing) mediaFrame = requestAnimationFrame(tick);
  }

  function playMedia() {
    stopClip();
    const currentMedia = media;
    currentMedia.play().catch(error => {
      if (currentMedia !== media || error.name === 'AbortError' || media.error) return;
      mediaMessage('无法开始播放，请再点一次播放按钮。');
    });
  }

  // FFmpeg streams are not seekable. Restart decoding at the requested time
  // and translate their zero-based timestamps back to the original timeline.
  function seek(time, resume) {
    if (fallback) {
      offset = Math.min(time, Math.max(0, seekBar.max - .01));
      media.src = doc.fallback_url + '&start=' + ms(offset);
      media.playbackRate = speed();
    } else {
      media.currentTime = time;
    }
    showPosition(time);
    if (resume) playMedia();
  }

  function togglePlayback() {
    if (!media.paused) return pause();
    if (!apply()) return;
    if (loop() && (position() < startOf(index) || position() >= endOf(index))) {
      seek(startOf(index), true);
    } else if (media.ended) {
      select(0);
      seek(0, true);
    } else playMedia();
  }

  function jump(n) {
    if (n < 0 || n >= entries.length || !apply()) return;
    select(n);
    seek(startOf(n), el('Editor').hidden);
  }

  function volume() {
    const muted = el('Mute').getAttribute('aria-pressed') === 'true';
    const value = Number(el('Volume').value);
    if (media) {
      media.muted = muted;
      media.volume = value;
    }
    if (gain) gain.gain.value = muted ? 0 : value;
  }

  function attachMedia() {
    fallback = scrubbing = false;
    offset = 0;
    const player = media = document.createElement(doc.media_kind === 'video' ? 'video' : 'audio');
    player.playsInline = true;
    player.preload = 'metadata';
    player.defaultPlaybackRate = player.playbackRate = speed();
    player.setAttribute('aria-label', doc.title);
    player.onclick = togglePlayback;
    player.onloadedmetadata = () => {
      updateDuration();
      // Some browsers silently drop an unsupported video track and play the
      // audio alone. Retry once, then collapse genuinely audio-only containers.
      if (player.tagName === 'VIDEO' && !player.videoWidth) {
        if (!fallback && doc.fallback_url) return useFallback();
        player.hidden = true;
      }
    };
    player.onplay = () => { stopClip(); showPlaying(true); };
    player.onpause = () => showPlaying(false);
    let audioCheckStart = null;
    player.oncanplay = () => mediaMessage();
    player.onplaying = () => {
      mediaMessage();
      // All aligned materials have audio. A browser can still play the picture
      // and silently discard an unsupported audio track (e.g. AC-3 in MKV).
      if (!player.videoWidth || fallback || !doc.fallback_url) return;
      if (player.audioTracks?.length === 0 || player.mozHasAudio === false) return useFallback();
      if (player.webkitAudioDecodedByteCount === 0) audioCheckStart = player.currentTime;
    };
    player.ontimeupdate = () => {
      if (audioCheckStart !== null && !fallback && !player.paused && !player.seeking &&
          player.currentTime - audioCheckStart >= .25) {
        const start = audioCheckStart;
        audioCheckStart = null;
        // Count decoded bytes, not volume. A quiet intro still decodes audio.
        if (player.webkitAudioDecodedByteCount === 0 && !player.muted && player.volume > 0) {
          return useFallback(start);
        }
      }
      syncPlayback();
    };
    player.onended = () => {
      if (loop()) seek(startOf(index), true);
    };
    function useFallback(start = position()) {
      const resume = !player.paused || el('Play').classList.contains('playing');
      fallback = true;
      mediaMessage('正在切换到 FFmpeg 兼容播放…');
      seek(start, resume);
    }
    player.onerror = () => {
      if (!fallback && doc.fallback_url) return useFallback();
      showPlaying(false);
      mediaMessage('无法播放，请检查素材文件和 FFmpeg。仍可查看字幕或打开校对。');
    };
    // A browser may silently pick a different language on multi-track media.
    if (doc.multiple_audio && doc.fallback_url) useFallback(0);
    else player.src = doc.media_url;
    el('Media').replaceChildren(player);
    volume();
    updateDuration();
    showPlaying(false);
    mediaMessage();
    showPosition(0);
  }

  function releaseMedia() {
    if (!media) return;
    showPlaying(false);
    media.onloadedmetadata = media.onplay = media.onpause = media.onplaying = media.oncanplay =
      media.ontimeupdate = media.onended = media.onerror = media.onclick = null;
    media.removeAttribute('src');
    media.load();
    media.remove();
    media = activeWord = null;
  }

  el('Play').onclick = togglePlayback;
  el('Prev').onclick = () => jump(index - 1);
  el('Next').onclick = () => jump(index + 1);
  el('Volume').oninput = () => {
    el('Mute').setAttribute('aria-pressed', el('Volume').valueAsNumber === 0);
    volume();
  };
  el('Mute').onclick = () => {
    const btn = el('Mute');
    btn.setAttribute('aria-pressed', btn.getAttribute('aria-pressed') !== 'true');
    if (!el('Volume').valueAsNumber) el('Volume').value = 1;
    volume();
  };
  el('Speed').onchange = () => {
    stopClip();
    media.defaultPlaybackRate = media.playbackRate = speed();
  };
  el('Loop').onchange = () => {
    stopClip();
    if (loop() && (position() < startOf(index) || position() >= endOf(index))) {
      seek(startOf(index), !media.paused);
    }
  };
  seekBar.oninput = () => {
    if (!scrubbing) {
      resumeAfterSeek = !media.paused;
      scrubbing = true;
      pause();
    }
    el('Elapsed').textContent = clock(seekBar.valueAsNumber);
  };
  seekBar.onchange = () => {
    scrubbing = false;
    if (!apply()) return showPosition(position());
    let time = seekBar.valueAsNumber;
    const n = lineAt(time);
    if (loop() && (time < startOf(n) || time >= endOf(n))) time = startOf(n);
    select(n);
    seek(time, resumeAfterSeek);
  };

  function drawWave() {
    if (!doc || !clip || panel.hidden) return;
    const canvas = el('Wave');
    const width = canvas.clientWidth, height = canvas.clientHeight;
    if (!width) return;
    const scale = window.devicePixelRatio || 1;
    canvas.width = width * scale;
    canvas.height = height * scale;
    const ctx = canvas.getContext('2d');
    ctx.scale(scale, scale);
    const style = getComputedStyle(panel);
    const x = t => (t - clip.start) / clip.duration * width;
    const a = x(Number(el('Start').value)), b = x(Number(el('End').value));
    ctx.fillStyle = style.getPropertyValue('--accent-soft');
    ctx.fillRect(a, 0, b - a, height);
    const step = clip.samples.length / width;
    if (clip.width !== width) {
      clip.width = width;
      clip.peaks = [];
      let peak = .005;
      for (let i = 0; i < width; i += 2) {
        let amp = 0;
        for (let j = Math.floor(i * step); j < Math.min(clip.samples.length, (i + 2) * step); j++) {
          amp = Math.max(amp, Math.abs(clip.samples[j]));
        }
        clip.peaks.push(amp);
        peak = Math.max(amp, peak);
      }
      clip.peak = peak;
    }
    clip.peaks.forEach((amp, n) => {
      const h = Math.max(1, amp / clip.peak * (height - 12));
      ctx.fillStyle = style.getPropertyValue(2 * n >= a && 2 * n < b ? '--section' : '--muted');
      ctx.fillRect(2 * n, (height - h) / 2, 1.3, h);
    });
    ctx.fillStyle = style.getPropertyValue('--section');
    for (const p of [a, b]) {
      ctx.fillRect(p - 1, 0, 2, height);
      ctx.fillRect(p - 4, 0, 8, 8);
    }
  }

  function outsideClip(start, end) {
    // A retained legacy AAC word can end just beyond the playable samples.
    const audibleEnd = Math.min(end, (doc.duration_ms ?? Infinity) / 1000);
    return start < clip.start || audibleEnd > clip.start + clip.duration + .01;
  }

  async function loadClip() {
    stopClip();
    request?.abort();
    const active = request = new AbortController();
    clip = null;
    el('Wave').width = 0;
    el('AudioState').textContent = '正在读取音频…';
    el('PlayWord').disabled = el('PlayLine').disabled = true;
    const words = line().words;
    let start = Math.max(0, ms(words[0].start - .65));
    let end = ms(words.at(-1).end + .65);
    if (end - start > 89) {
      start = Math.max(0, ms(current().start - 1));
      end = Math.min(start + 89, current().end + 1);
    }
    const query = new URLSearchParams({id:doc.id, start, end, original:el('Original').checked ? 1 : 0});
    try {
      const resp = await fetch('/api/review/audio?' + query, {
        headers:{'X-Miraa-Token': MIRAA_TOKEN}, signal:active.signal
      });
      if (!resp.ok) throw Error((await resp.json()).error);
      const samples = new Float32Array(await resp.arrayBuffer());
      if (request !== active) return;
      clip = {start, samples, duration:samples.length / 16000};
      el('From').textContent = fmt(start);
      el('To').textContent = fmt(start + clip.duration);
      el('AudioState').textContent = '';
      el('PlayWord').disabled = false;
      el('PlayLine').disabled = outsideClip(words[0].start, words.at(-1).end);
      drawWave();
    } catch (error) {
      if (request === active) el('AudioState').textContent = error.message || '暂时无法试听';
    }
  }

  function play(whole) {
    if (!apply() || !clip) return;
    pause();
    try {
      audio ??= new AudioContext();
      audio.resume().catch(error => status(error.message, true));
      const words = line().words;
      const from = whole ? words[0].start : current().start;
      const to = whole ? words.at(-1).end : current().end;
      const offset = Math.max(0, from - clip.start);
      const length = Math.min(to - from, clip.duration - offset);
      if (length <= 0) throw Error('所选时间超出音频范围。');
      if (!clip.buffer) {
        clip.buffer = audio.createBuffer(1, clip.samples.length, 16000);
        clip.buffer.copyToChannel(clip.samples, 0);
      }
      source = audio.createBufferSource();
      source.buffer = clip.buffer;
      if (!gain) {
        gain = audio.createGain();
        gain.connect(audio.destination);
        volume();
      }
      source.connect(gain);
      source.playbackRate.value = speed();
      source.loop = loop();
      source.loopStart = offset;
      source.loopEnd = offset + length;
      const since = audio.currentTime;
      source.onended = stopClip;
      if (source.loop) source.start(since, offset);
      else source.start(since, offset, length);
      el('Stop').disabled = false;
      el('Cursor').hidden = false;
      function tick() {
        const elapsed = (audio.currentTime - since) * source.playbackRate.value;
        const t = from + (source.loop ? elapsed % length : Math.min(length, elapsed));
        el('Cursor').style.left = ((t - clip.start) / clip.duration * 100) + '%';
        const button = el('Words').children[words.findIndex(w => w.start <= t && t < w.end)];
        if (button !== playingButton) {
          playingButton?.classList.remove('playing');
          button?.classList.add('playing');
          playingButton = button;
        }
        frame = requestAnimationFrame(tick);
      }
      tick();
    } catch (error) {
      pause();
      status(error.message, true);
    }
  }

  function pending(n) {
    return flags.has(n + 1) && !reviewed.has(n + 1);
  }

  function updateEntry(n) {
    const row = doc.lines[n], entry = entries[n];
    const stamp = document.createElement('small');
    stamp.textContent = clock(row.words[0].start);
    stamp.title = fmt(row.words[0].start);
    const lyrics = document.createElement('span');
    lyrics.className = 'rv-ja';
    lyrics.lang = 'ja';
    for (const w of row.words) {
      const word = document.createElement('span');
      word.textContent = w.word;
      lyrics.append(word);
    }
    const lines = document.createElement('span');
    lines.append(lyrics);
    if (row.chinese) {
      const cn = document.createElement('span');
      cn.className = 'rv-cn';
      cn.textContent = row.chinese;
      lines.append(cn);
    }
    entry.replaceChildren(stamp, lines);
    if (pending(n) || reviewed.has(n + 1)) {
      const note = document.createElement('small');
      note.className = pending(n) ? 'flagged' : 'reviewed';
      note.textContent = pending(n) ? '待校对' : '已校对';
      entry.append(note);
    }
    entry.setAttribute('aria-current', n === index);
  }

  function renderCount() {
    const count = [...flags.keys()].filter(n => !reviewed.has(n)).length;
    el('Count').textContent = '字幕 · ' + doc.lines.length + ' 句';
    el('NextFlag').hidden = !count;
    el('NextFlag').title = count + ' 句待校对';
  }

  // Applying a field on blur can move the pressed button before mouseup
  // when a word, translation or error wraps. These buttons apply on click.
  function deferFieldBlur(event) {
    if (event.button === 0) event.preventDefault();
  }

  function renderControls() {
    const row = line();
    el('Position').textContent = '第 ' + (index + 1) + ' / ' + doc.lines.length + ' 句';
    el('Checked').checked = reviewed.has(index + 1);
    el('Flag').hidden = !pending(index);
    el('Flag').textContent = flags.get(index + 1) || '';
    // A field's change event runs between pointerdown and click. Keep the
    // pressed word button alive while committing the previous edit.
    const buttons = el('Words');
    if (buttons.childElementCount !== row.words.length) {
      buttons.replaceChildren(...row.words.map((_, i) => {
        const btn = document.createElement('button');
        btn.onmousedown = deferFieldBlur;
        btn.onclick = () => {
          if (!apply()) return;
          btn.focus({preventScroll:true});
          select(index, i);
        };
        return btn;
      }));
    }
    row.words.forEach((w, i) => {
      const btn = buttons.children[i];
      if (btn.textContent !== w.word) btn.textContent = w.word;
      btn.setAttribute('aria-pressed', i === wordIndex);
      btn.title = fmt(w.start) + ' – ' + fmt(w.end);
    });
    el('Translation').textContent = row.chinese || '';
    el('Text').value = current().word;
    el('Start').value = current().start.toFixed(3);
    el('End').value = current().end.toFixed(3);
    el('ChineseLabel').hidden = row.chinese === null;
    el('Chinese').value = row.chinese || '';
    drawWave();
  }

  function select(n, wi = 0, following = false) {
    if (!following) pause();
    const reload = n !== index || !clip;
    entries[index]?.setAttribute('aria-current', 'false');
    index = n;
    wordIndex = wi;
    const entry = entries[n];
    entry.setAttribute('aria-current', 'true');
    const list = el('List');
    const top = entry.getBoundingClientRect().top - list.getBoundingClientRect().top;
    if (!entry.hidden && (top < 0 || top + entry.offsetHeight > list.clientHeight)) {
      list.scrollTop += top - (list.clientHeight - entry.offsetHeight) / 2;
    }
    el('Prev').disabled = !index;
    el('Next').disabled = index === entries.length - 1;
    if (el('Editor').hidden) return;
    renderControls();
    if (reload || outsideClip(current().start, current().end)) loadClip();
  }

  function boundsMs() {
    const words = line().words;
    const prev = words[wordIndex - 1] || doc.lines[index - 1]?.words.at(-1);
    const next = words[wordIndex + 1] || doc.lines[index + 1]?.words[0];
    return [millis(prev?.end ?? 0), next ? millis(next.start) : (doc.duration_ms ?? Infinity)];
  }

  function apply() {
    if (!doc || saving) return false;
    if (el('Editor').hidden) return true;
    const startMs = millis(el('Start').valueAsNumber), endMs = millis(el('End').valueAsNumber);
    const [before, after] = boundsMs();
    const word = el('Text').value, chinese = line().chinese === null ? null : el('Chinese').value;
    if (!word || (chinese !== null && !chinese.trim())) {
      status('请填写日语词语和中文译文。', true);
      return false;
    }
    const retainedTail = index === doc.lines.length - 1 && wordIndex === line().words.length - 1 &&
      endMs === doc.legacy_end_ms && startMs < after;
    if (!(before <= startMs && startMs < endMs && (endMs <= after || retainedTail))) {
      status('起止时间须在 ' + fmt(before / 1000) + ' 和 ' + (isFinite(after) ? fmt(after / 1000) : '音频末尾') + ' 之间，且结束晚于开始。', true);
      return false;
    }
    const start = startMs / 1000, end = endMs / 1000;
    const checked = el('Checked').checked;
    const w = current();
    if (w.word === word && w.start === start && w.end === end && chinese === line().chinese
        && checked === reviewed.has(index + 1)) return true;
    undo.push({index, wordIndex, word:{...w}, chinese:line().chinese, checked:reviewed.has(index + 1)});
    pause();
    Object.assign(w, {word, start, end});
    line().chinese = chinese;
    if (checked) reviewed.add(index + 1); else reviewed.delete(index + 1);
    markDirty();
    updateEntry(index);
    renderCount();
    renderControls();
    if (clip && outsideClip(start, end)) loadClip();
    return true;
  }

  function search() {
    const query = el('Search').value.trim().toLowerCase();
    entries.forEach((btn, n) => {
      const row = doc.lines[n];
      btn.hidden = !(text(row) + ' ' + (row.chinese || '')).toLowerCase().includes(query);
    });
    el('NoMatch').hidden = entries.some(entry => !entry.hidden);
  }

  function leave() {
    if (!canDiscard()) return false;
    pause();
    ++openSeq;
    request?.abort();
    releaseMedia();
    request = clip = doc = entries = null;
    dragging = null;
    el('List').replaceChildren();
    panel.hidden = el('Editor').hidden = true;
    el('EditToggle').setAttribute('aria-expanded', 'false');
    $('listenLibrary').hidden = false;
    dirty = false;
    undo = [];
    return true;
  }

  async function open(id) {
    if (!leave()) return;
    if (currentPage !== 'listen') switchPage('listen');
    const seq = openSeq;
    try {
      const data = await api('/api/review?id=' + encodeURIComponent(id));
      if (seq !== openSeq) return;
      doc = {...data, id};
      index = wordIndex = 0;
      flags = new Map();
      for (const flag of data.flags) {
        if (!doc.lines[flag.line - 1]) continue;
        flags.set(flag.line, [flags.get(flag.line), flag.reason].filter(Boolean).join(' '));
      }
      reviewed = new Set(data.reviewed);
      el('Title').title = el('Title').textContent = doc.title;
      el('OriginalLabel').hidden = !data.vocals;
      el('Original').checked = el('Loop').checked = false;
      el('Search').value = '';
      el('NoMatch').hidden = true;
      el('Undo').disabled = el('Save').disabled = true;
      status('首次保存会保留原结果备份。');
      entries = data.lines.map((row, n) => {
        const btn = document.createElement('button');
        btn.onclick = () => jump(n);
        return btn;
      });
      entries.forEach((entry, n) => updateEntry(n));
      el('List').replaceChildren(...entries);
      $('listenLibrary').hidden = true;
      panel.hidden = false;
      renderCount();
      select(0);
      attachMedia();
      window.scrollTo(0, 0);
      el('Close').focus({preventScroll:true});
    } catch (error) {
      if (seq !== openSeq) return;
      leave();
      showToast(error.message, true);
    }
  }

  function button(id, count = 0) {
    const btn = document.createElement('button');
    btn.className = 'btn sm rv-open';
    btn.textContent = '试听';
    btn.title = count ? count + ' 句建议试听，可跳过' : '播放素材，可按需校对字幕';
    btn.onclick = event => {
      event.stopPropagation();
      open(id);
    };
    return btn;
  }

  let lastResults;
  function renderLibrary(next) {
    el('Save').textContent = next.sharing || next.sharing_preparing ? '停止投送并保存' : '保存校对';
    if (!panel.hidden) return;
    const query = $('listenSearch').value.trim().toLowerCase();
    const items = next.library_items.filter(item => item.reviewable);
    $('listenRoot').value = next.library_root;
    $('listenNote').textContent = next.checked.length ? '与投送共用目录，切换会清空投送勾选' : '与投送共用目录';
    $('listenErrors').hidden = !next.library_errors.length;
    $('listenErrors').textContent = next.library_errors.join('；').slice(0, 160);
    const key = JSON.stringify([items, query, !items.length && next.scanning]);
    if (key === lastResults) return;
    lastResults = key;
    const rows = [];
    for (const item of items) {
      if (!item.entry.title.toLowerCase().includes(query)) continue;
      const row = document.createElement('div');
      row.className = 'listen-item';
      const type = document.createElement('span');
      type.className = 'listen-type';
      type.textContent = item.entry.video.split('.').pop().toUpperCase();
      const main = document.createElement('div');
      main.className = 'list-main';
      const title = document.createElement('div');
      title.className = 'list-title';
      title.textContent = item.entry.title;
      const sub = document.createElement('div');
      sub.className = 'list-sub';
      sub.textContent = [
        item.entry.chinese ? '日语逐词 · 中文' : '日语逐词',
        (item.created || '').replace('T', ' ').slice(0, 16),
        item.pending_review ? item.pending_review + ' 句待校对' : ''
      ].filter(Boolean).join('  ·  ');
      main.append(title, sub);
      row.append(type, main, button(item.id, item.pending_review));
      rows.push(row);
    }
    $('listenCount').textContent = rows.length;
    if (!rows.length) {
      const empty = document.createElement('div');
      empty.className = 'list-empty';
      empty.textContent = items.length ? '没有匹配的素材' : next.scanning ? '正在读取结果…'
        : '还没有可试听的素材。请先完成字幕处理，或选择其他结果目录。';
      rows.push(empty);
    }
    $('listenList').replaceChildren(...rows);
  }
  $('listenSearch').oninput = () => renderLibrary(state);

  function setEditing(editing, n = index, wi = wordIndex) {
    pause();
    el('Editor').hidden = !editing;
    el('EditToggle').setAttribute('aria-expanded', editing);
    if (editing) select(n, wi);
    else {
      request?.abort();
      request = clip = null;
    }
  }
  el('EditToggle').onclick = () => {
    if (apply()) setEditing(el('Editor').hidden);
  };
  el('Editor').addEventListener('focusin', event => {
    if (event.target.matches('input')) pause();
  });

  el('Wave').onpointerdown = e => {
    if (!clip || saving) return;
    const rect = el('Wave').getBoundingClientRect();
    const t = clip.start + (e.clientX - rect.left) / rect.width * clip.duration;
    dragging = Math.abs(t - current().start) <= Math.abs(t - current().end) ? 'Start' : 'End';
    el('Wave').setPointerCapture(e.pointerId);
    pause();
  };
  el('Wave').onpointermove = e => {
    if (!dragging || !clip) return;
    const rect = el('Wave').getBoundingClientRect();
    const t = clip.start + (e.clientX - rect.left) / rect.width * clip.duration;
    const [before, after] = boundsMs();
    const min = dragging === 'Start' ? before : millis(current().start) + 1;
    const max = dragging === 'Start' ? millis(current().end) - 1 : after;
    const point = Math.min(max, millis(clip.start + clip.duration), Math.max(min, millis(clip.start), millis(t)));
    el(dragging).value = (point / 1000).toFixed(3);
    drawWave();
  };
  el('Wave').onlostpointercapture = () => {
    if (dragging) apply();
    dragging = null;
  };
  for (const id of ['Text', 'Start', 'End', 'Chinese', 'Checked']) {
    el(id).oninput = markDirty;
    el(id).onchange = apply;
  }
  el('PlayWord').onclick = () => play(false);
  el('PlayLine').onclick = () => play(true);
  el('Stop').onclick = pause;
  el('Original').onchange = loadClip;
  el('Search').oninput = search;
  el('NextFlag').onclick = () => {
    if (!apply()) return;
    el('Search').value = '';
    search();
    for (let offset = 1; offset <= doc.lines.length; offset++) {
      const next = (index + offset) % doc.lines.length;
      if (pending(next)) {
        setEditing(true, next, 0);
        seek(startOf(next), false);
        return;
      }
    }
  };
  el('Close').onclick = () => {
    if (leave()) {
      renderLibrary(state);
      refreshLibrary();
      window.scrollTo(0, 0);
    }
  };
  el('Undo').onmousedown = el('Save').onmousedown = deferFieldBlur;
  el('Undo').onclick = () => {
    // Invalid fields have not entered the undo stack. Discard just those
    // fields first, leaving the previous valid edit available for undo.
    const item = apply() ? undo.pop() : null;
    if (item) {
      const row = doc.lines[item.index];
      row.words[item.wordIndex] = item.word;
      row.chinese = item.chinese;
      if (item.checked) reviewed.add(item.index + 1); else reviewed.delete(item.index + 1);
      updateEntry(item.index);
      renderCount();
      select(item.index, item.wordIndex);
      seek(startOf(item.index), false);
    } else renderControls();
    dirty = undo.length !== 0;
    el('Undo').disabled = el('Save').disabled = !dirty;
    status(dirty ? '已撤销一次修改，仍有未保存的改动。' : '已恢复到最近保存的状态。');
  };
  el('Save').onclick = async () => {
    if (!apply()) return;
    pause();
    const stopSharing = state.sharing || state.sharing_preparing;
    const revision = state.share_revision;
    if (stopSharing && !confirm('停止投送会中断所有设备正在进行的下载。确定停止投送并保存校对吗？')) return;
    saving = true;
    panel.inert = true;
    try {
      if (stopSharing) {
        status('正在停止投送…');
        let next = await api('/api/share/stop', {share_revision:revision});
        const deadline = performance.now() + 10000;
        while (next.sharing_preparing && next.share_revision === revision && performance.now() < deadline) {
          await new Promise(resolve => setTimeout(resolve, 200));
          next = await api('/api/state');
        }
        renderState(next);
        if (next.sharing || next.sharing_preparing || next.share_revision !== revision) {
          throw Error('投送仍在进行或已切换，本次修改尚未保存，请稍后重试。');
        }
      }
      const saved = await api('/api/review/save', {
        id:doc.id, revision:doc.revision, lines:doc.lines, reviewed:[...reviewed]
      });
      doc.revision = saved.revision;
      doc.legacy_end_ms = saved.legacy_end_ms;
      dirty = false;
      undo = [];
      el('Undo').disabled = el('Save').disabled = true;
      status('已保存 · 投送会使用最新字幕。');
      showToast('校对已保存到结果目录');
    } catch (error) {
      status(error.message, true);
    } finally {
      saving = false;
      panel.inert = false;
    }
  };
  new ResizeObserver(drawWave).observe(el('WaveBox'));
  new MutationObserver(drawWave).observe(document.documentElement, {attributes:true, attributeFilter:['data-theme']});
  window.addEventListener('beforeunload', event => {
    if (dirty) {
      event.preventDefault();
      event.returnValue = '';
    }
  });
  return {button, leave, renderLibrary, canDiscard, hasChanges: () => dirty || saving};
})();
