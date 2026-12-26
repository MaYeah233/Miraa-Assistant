// One optional editor shared by the completed queue and the results list.
// It lives outside the lists so polling never replaces an active input.
const reviewEditor = (() => {
  const panel = $('reviewPanel');
  const el = name => $('rv' + name);
  const fmt = seconds => {
    const t = Math.round(seconds * 1000);
    return Math.floor(t / 60000) + ':' + String(Math.floor(t / 1000) % 60).padStart(2, '0')
      + '.' + String(t % 1000).padStart(3, '0');
  };
  const ms = value => Math.round(value * 1000) / 1000;
  let doc, index = 0, wordIndex = 0, dirty = false, saving = false, openSeq = 0;
  let flags, reviewed, entries, undo = [];
  let audio, clip, source, frame, request, dragging, playingButton;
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

  async function loadClip() {
    pause();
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
      el('PlayLine').disabled = words[0].start < start || words.at(-1).end > start + clip.duration + .01;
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
      source.connect(audio.destination);
      source.playbackRate.value = Number(el('Speed').value);
      source.loop = el('Loop').checked;
      source.loopStart = offset;
      source.loopEnd = offset + length;
      const since = audio.currentTime;
      source.onended = pause;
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
    stamp.textContent = (n + 1) + ' · ' + fmt(row.words[0].start)
      + (reviewed.has(n + 1) ? '  ✓ 已校对' : pending(n) ? '  · 待校对' : '');
    entry.classList.toggle('flagged', pending(n));
    entry.replaceChildren(stamp, document.createTextNode(text(row)));
    entry.setAttribute('aria-current', n === index);
  }

  function renderControls() {
    const row = line();
    const count = [...flags.keys()].filter(n => !reviewed.has(n)).length;
    el('Count').textContent = count ? count + ' 句待校对' : '共 ' + doc.lines.length + ' 句';
    el('NextFlag').disabled = !count;
    el('Position').textContent = '第 ' + (index + 1) + ' / ' + doc.lines.length + ' 句';
    el('Checked').checked = reviewed.has(index + 1);
    el('Flag').hidden = !pending(index);
    el('Flag').textContent = flags.get(index + 1) || '';
    el('Words').replaceChildren(...row.words.map((w, i) => {
      const btn = document.createElement('button');
      btn.textContent = w.word;
      btn.setAttribute('aria-pressed', i === wordIndex);
      btn.title = fmt(w.start) + ' – ' + fmt(w.end);
      btn.onclick = () => { if (apply()) select(index, i); };
      return btn;
    }));
    el('Translation').textContent = row.chinese || '';
    el('Text').value = current().word;
    el('Start').value = current().start.toFixed(3);
    el('End').value = current().end.toFixed(3);
    el('ChineseLabel').hidden = row.chinese === null;
    el('Chinese').value = row.chinese || '';
    drawWave();
  }

  function select(n, wi = 0) {
    pause();
    const reload = n !== index || !clip;
    entries[index]?.setAttribute('aria-current', 'false');
    index = n;
    wordIndex = wi;
    const entry = entries[n];
    entry.setAttribute('aria-current', 'true');
    const list = el('List');
    const top = entry.getBoundingClientRect().top - list.getBoundingClientRect().top;
    if (top < 0 || top + entry.offsetHeight > list.clientHeight) list.scrollTop += top;
    renderControls();
    if (reload || current().start < clip.start || current().end > clip.start + clip.duration + .01) loadClip();
  }

  function bounds() {
    const words = line().words;
    const prev = words[wordIndex - 1] || doc.lines[index - 1]?.words.at(-1);
    const next = words[wordIndex + 1] || doc.lines[index + 1]?.words[0];
    return [prev?.end ?? 0, next?.start ?? doc.duration ?? Infinity];
  }

  function apply() {
    if (!doc || saving) return false;
    const start = ms(el('Start').valueAsNumber), end = ms(el('End').valueAsNumber);
    const [before, after] = bounds();
    const word = el('Text').value, chinese = line().chinese === null ? null : el('Chinese').value;
    if (!word || (chinese !== null && !chinese.trim())) {
      status('请填写日语词语和中文译文。', true);
      return false;
    }
    if (!(before <= start && start < end && end <= after + 1e-7)) {
      status('起止时间须在 ' + fmt(before) + ' 和 ' + (isFinite(after) ? fmt(after) : '音频末尾') + ' 之间，且结束晚于开始。', true);
      return false;
    }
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
    renderControls();
    if (clip && (start < clip.start || end > clip.start + clip.duration + .01)) loadClip();
    return true;
  }

  function search() {
    const query = el('Search').value.trim().toLowerCase();
    entries.forEach((btn, n) => {
      const row = doc.lines[n];
      btn.hidden = !(text(row) + ' ' + (row.chinese || '')).toLowerCase().includes(query);
    });
  }

  function close() {
    pause();
    ++openSeq;
    request?.abort();
    request = clip = doc = entries = null;
    panel.hidden = true;
    dirty = false;
    undo = [];
  }

  async function open(id, page) {
    if (doc?.id === id) {
      $('page-' + page).append(panel);
      panel.scrollIntoView({block:'center'});
      drawWave();
      return;
    }
    if (!canDiscard()) return;
    close();
    const seq = openSeq;
    try {
      const data = await api('/api/review?id=' + encodeURIComponent(id));
      if (seq !== openSeq) return;
      doc = {...data, id};
      flags = new Map();
      for (const flag of data.flags) {
        if (!doc.lines[flag.line - 1]) continue;
        flags.set(flag.line, [flags.get(flag.line), flag.reason].filter(Boolean).join(' '));
      }
      reviewed = new Set(data.reviewed);
      el('Title').textContent = doc.title;
      el('OriginalLabel').hidden = !data.vocals;
      el('Original').checked = false;
      el('Search').value = '';
      el('Undo').disabled = el('Save').disabled = true;
      status('可跳过校对，直接投送。首次保存会保留原结果备份。');
      entries = data.lines.map((row, n) => {
        const btn = document.createElement('button');
        btn.onclick = () => { if (apply()) select(n); };
        return btn;
      });
      entries.forEach((entry, n) => updateEntry(n));
      el('List').replaceChildren(...entries);
      $('page-' + page).append(panel);
      panel.hidden = false;
      select(0);
      panel.scrollIntoView({block:'center'});
    } catch (error) { showToast(error.message, true); }
  }

  function button(id, page, count = 0) {
    const btn = document.createElement('button');
    btn.className = 'btn sm rv-open';
    btn.textContent = '校对与试听' + (count ? ' · ' + count : '');
    btn.title = count ? count + ' 句建议试听，可跳过' : '可选，直接在这里校对';
    btn.onclick = event => {
      event.stopPropagation();
      open(id, page);
    };
    return btn;
  }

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
    const [before, after] = bounds();
    const min = dragging === 'Start' ? before : current().start + .001;
    const max = dragging === 'Start' ? current().end - .001 : after;
    el(dragging).value = Math.min(max, clip.start + clip.duration, Math.max(min, clip.start, t)).toFixed(3);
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
  el('Speed').onchange = el('Loop').onchange = pause;
  el('Original').onchange = loadClip;
  el('Search').oninput = search;
  el('NextFlag').onclick = () => {
    if (!apply()) return;
    el('Search').value = '';
    search();
    for (let offset = 1; offset <= doc.lines.length; offset++) {
      const next = (index + offset) % doc.lines.length;
      if (pending(next)) return select(next);
    }
  };
  el('Close').onclick = () => { if (canDiscard()) close(); };
  el('Undo').onclick = () => {
    const item = undo.pop();
    if (item) {
      const row = doc.lines[item.index];
      row.words[item.wordIndex] = item.word;
      row.chinese = item.chinese;
      if (item.checked) reviewed.add(item.index + 1); else reviewed.delete(item.index + 1);
      updateEntry(item.index);
      select(item.index, item.wordIndex);
    } else renderControls();
    dirty = undo.length !== 0;
    el('Undo').disabled = el('Save').disabled = !dirty;
    status(dirty ? '已撤销一次修改，仍有未保存的改动。' : '已恢复到最近保存的状态。');
  };
  el('Save').onclick = async () => {
    if (!apply()) return;
    saving = true;
    panel.inert = true;
    try {
      const saved = await api('/api/review/save', {
        id:doc.id, revision:doc.revision, lines:doc.lines, reviewed:[...reviewed]
      });
      doc.revision = saved.revision;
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
  return {button, pause, canDiscard, hasChanges: () => dirty || saving};
})();
