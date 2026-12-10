// Terminal page: shell sessions on the server's machine (TERMINAL=true). Tabs are sessions, kept on the server
// until closed or idle. A small xterm-style emulator draws the screen: cursor addressing, scroll regions, the
// alternate screen (less, git log, lazygit, vim), colors, mouse reporting and DSR replies. shortcut: no
// combining characters, wide characters by range; upgrade by vendoring a real terminal emulator.
import { html, useState, useEffect, useRef, api, toast, cx } from './lib.js';
import { Icon } from './icons.js';

const KEYS = { Enter: '\r', Backspace: '\x7f', Tab: '\t', Escape: '\x1b', Delete: '\x1b[3~', Insert: '\x1b[2~', PageUp: '\x1b[5~', PageDown: '\x1b[6~',
  F1: '\x1bOP', F2: '\x1bOQ', F3: '\x1bOR', F4: '\x1bOS', F5: '\x1b[15~', F6: '\x1b[17~', F7: '\x1b[18~', F8: '\x1b[19~', F9: '\x1b[20~',
  F10: '\x1b[21~', F11: '\x1b[23~', F12: '\x1b[24~' };
const CURSOR_KEYS = { ArrowUp: 'A', ArrowDown: 'B', ArrowRight: 'C', ArrowLeft: 'D', Home: 'H', End: 'F' }; // ESC O x in application mode
const HISTORY_CHUNK = 100, HISTORY_CHUNKS = 11; // lines scrolled off the top are kept as HTML, a chunk at a time
// ANSI colors 0-15 in the theme's own colors, so output stays readable in every theme.
const ANSI = ['--tx-off', '--bad', '--ok', '--warn', '--info', '--ac-tx', '--info', '--tx-2',
  '--tx-3', '--bad', '--ok', '--warn', '--info', '--ac-tx', '--info', '--tx'].map((v) => `var(${v})`);
const CUBE = [0, 95, 135, 175, 215, 255];
const color256 = (n) => (n < 16 ? ANSI[n] : n < 232 ? `rgb(${CUBE[((n - 16) / 36) | 0]},${CUBE[(((n - 16) / 6) | 0) % 6]},${CUBE[(n - 16) % 6]})` : `rgb(${8 + (n - 232) * 10},${8 + (n - 232) * 10},${8 + (n - 232) * 10})`);
const GRAPHICS = { j: '┘', k: '┐', l: '┌', m: '└', n: '┼', q: '─', t: '├', u: '┤', v: '┴', w: '┬', x: '│', '`': '◆', a: '▒' }; // DEC line drawing
const BLANK = [' ', '']; // one shared empty cell; a cell is [char, css] and is replaced, never edited
const blankRow = (cols) => Array(cols).fill(BLANK);
const wide = (c) => (c >= 0x1100 && c <= 0x115f) || (c >= 0x2e80 && c <= 0xa4cf) || (c >= 0xac00 && c <= 0xd7a3) || (c >= 0xf900 && c <= 0xfaff)
  || (c >= 0xfe30 && c <= 0xfe6f) || (c >= 0xff00 && c <= 0xff60) || (c >= 0xffe0 && c <= 0xffe6) || (c >= 0x1f300 && c <= 0x1f64f)
  || (c >= 0x1f900 && c <= 0x1f9ff) || (c >= 0x20000 && c <= 0x3fffd);
const escapeHtml = (t) => t.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
const INCOMPLETE = /^\x1b(?:\[[0-9;:?<=>]*[ -/]*|\][^\x07\x1b]*\x1b?|[ -/]*)$/; // a sequence cut off at the end of a chunk
const SEQUENCE = /^\x1b(?:\[([0-9;:?<=>]*)([ -/]*[@-~])|\][^\x07\x1b]*(?:\x07|\x1b\\)|[ -/]+[0-~]|[0-~])/;

// Apply SGR codes (the colors and text styles) to a style object; returns the CSS for it.
function sgr(st, codes) {
  for (let i = 0; i < codes.length; i++) {
    const n = codes[i];
    if (n === 0) Object.keys(st).forEach((k) => delete st[k]);
    else if (n === 1) st.bold = 1; else if (n === 2) st.dim = 1; else if (n === 3) st.italic = 1; else if (n === 4) st.ul = 1; else if (n === 7) st.inv = 1;
    else if (n === 22) { delete st.bold; delete st.dim; } else if (n === 23) delete st.italic; else if (n === 24) delete st.ul; else if (n === 27) delete st.inv;
    else if (n >= 30 && n <= 37) st.fg = ANSI[n - 30]; else if (n >= 90 && n <= 97) st.fg = ANSI[n - 82]; else if (n === 39) delete st.fg;
    else if (n >= 40 && n <= 47) st.bg = ANSI[n - 40]; else if (n >= 100 && n <= 107) st.bg = ANSI[n - 92]; else if (n === 49) delete st.bg;
    else if (n === 38 || n === 48) {
      const key = n === 38 ? 'fg' : 'bg';
      if (codes[i + 1] === 5) { st[key] = color256(codes[i + 2] || 0); i += 2; }
      else if (codes[i + 1] === 2) { st[key] = `rgb(${codes[i + 2] || 0},${codes[i + 3] || 0},${codes[i + 4] || 0})`; i += 4; }
    }
  }
  const fg = st.inv ? st.bg || 'var(--bg)' : st.fg;
  const bg = st.inv ? st.fg || 'var(--tx)' : st.bg;
  return (fg ? `color:${fg};` : '') + (bg ? `background:${bg};` : '') + (st.bold ? 'font-weight:600;' : '') + (st.dim ? 'opacity:.7;' : '')
    + (st.italic ? 'font-style:italic;' : '') + (st.ul ? 'text-decoration:underline;' : '');
}

function rowHtml(row) {
  let end = row.length;
  while (end > 0 && row[end - 1] === BLANK) end--;
  let out = '';
  for (let i = 0; i < end;) {
    const css = row[i][1];
    let j = i, text = '';
    while (j < end && row[j][1] === css) text += row[j++][0];
    out += css ? `<span style="${css}">${escapeHtml(text)}</span>` : escapeHtml(text);
    i = j;
  }
  return `<div>${out || '\u200b'}</div>`;
}

// The screen: a rows x cols grid, the alternate screen, and the lines that scrolled off the top (main screen only).
// `reply` sends bytes back to the shell, for the programs that ask where the cursor is.
function screen(cols, rows, reply) {
  const s = { cols, rows, grid: Array.from({ length: rows }, () => blankRow(cols)), chunks: [{ id: 0, lines: [], html: null }], nextId: 1,
    cx: 0, cy: 0, top: 0, bottom: rows - 1, st: {}, css: '', pending: '', alt: null, saved: { cx: 0, cy: 0 }, altSaved: { cx: 0, cy: 0 }, // each screen has its own saved cursor, as in xterm
   
    cursor: true, mouse: 0, mouseSgr: false, appKeys: false, bracketed: false, wrap: true, graphics: false };
  const col = () => Math.min(s.cx, s.cols - 1);
  const slot = (pos) => { if (s.alt) s.altSaved = pos; else s.saved = pos; };
  const clamp = (n, max) => Math.max(0, Math.min(max, n));
  const pushHistory = (row) => {
    let chunk = s.chunks[s.chunks.length - 1];
    if (chunk.lines.length >= HISTORY_CHUNK) {
      chunk = { id: s.nextId++, lines: [], html: null };
      s.chunks.push(chunk);
      if (s.chunks.length > HISTORY_CHUNKS) s.chunks.shift();
    }
    chunk.lines.push(rowHtml(row));
    chunk.html = null;
  };
  const scrollUp = (n = 1) => {
    for (let k = 0; k < n; k++) {
      const [gone] = s.grid.splice(s.top, 1);
      s.grid.splice(s.bottom, 0, blankRow(s.cols));
      if (!s.alt && s.top === 0) pushHistory(gone);
    }
  };
  const scrollDown = (n = 1) => {
    for (let k = 0; k < n; k++) { s.grid.splice(s.bottom, 1); s.grid.splice(s.top, 0, blankRow(s.cols)); }
  };
  const lf = () => { if (s.cy === s.bottom) scrollUp(); else if (s.cy < s.rows - 1) s.cy++; };
  const reverseLf = () => { if (s.cy === s.top) scrollDown(); else if (s.cy > 0) s.cy--; };
  const put = (c) => {
    if (s.cx >= s.cols) { if (s.wrap) { s.cx = 0; lf(); } else s.cx = s.cols - 1; }
    s.grid[s.cy][s.cx++] = [s.graphics ? GRAPHICS[c] || c : c, s.css];
  };
  const eraseCells = (row, from, to) => { for (let k = from; k < to && k < s.cols; k++) row[k] = BLANK; };
  const enterAlt = () => {
    if (s.alt) return;
    s.saved = { cx: col(), cy: s.cy }; // ?1049 saves the cursor; apps may restore it (ESC 8) after leaving
    s.alt = { grid: s.grid, cx: s.cx, cy: s.cy, css: s.css, st: s.st };
    s.altSaved = { cx: 0, cy: 0 };
    s.st = {}; s.css = '';
    s.grid = Array.from({ length: s.rows }, () => blankRow(s.cols));
    s.cx = s.cy = 0; s.top = 0; s.bottom = s.rows - 1;
  };
  const leaveAlt = () => {
    if (!s.alt) return;
    ({ grid: s.grid, cx: s.cx, cy: s.cy, css: s.css, st: s.st } = s.alt);
    s.alt = null; s.top = 0; s.bottom = s.rows - 1;
    s.mouse = 0; s.appKeys = false; s.cursor = true; // a program that crashed may have left these on
  };
  const mode = (params, on) => {
    for (const p of params) {
      if (p === 25) s.cursor = on; else if (p === 1) s.appKeys = on; else if (p === 7) s.wrap = on; else if (p === 2004) s.bracketed = on;
      else if (p === 1000 || p === 1002 || p === 1003) s.mouse = on ? p : 0; else if (p === 1006) s.mouseSgr = on;
      else if (p === 1049 || p === 1047 || p === 47) { if (on) enterAlt(); else leaveAlt(); }
    }
  };
  const csi = (arg, final) => {
    const params = arg.replace(/^[?<=>]/, '').split(/[;:]/).map((x) => parseInt(x, 10) || 0);
    // Private queries like CSI ? u (kitty keys) and CSI ? 4 m share final bytes with real commands; only h, l and c use them.
    if (/^[?<=>]/.test(arg) && !'hlc'.includes(final)) return;
    const n = params[0] || 1;
    const row = s.grid[s.cy];
    switch (final) {
      case 'm': s.css = sgr(s.st, arg ? params : [0]); break;
      case 'A': s.cy = Math.max(s.cy >= s.top ? s.top : 0, s.cy - n); break;
      case 'B': s.cy = Math.min(s.cy <= s.bottom ? s.bottom : s.rows - 1, s.cy + n); break;
      case 'C': s.cx = Math.min(s.cols - 1, col() + n); break;
      case 'D': s.cx = Math.max(0, col() - n); break;
      case 'E': s.cy = clamp(s.cy + n, s.rows - 1); s.cx = 0; break;
      case 'F': s.cy = clamp(s.cy - n, s.rows - 1); s.cx = 0; break;
      case 'G': s.cx = clamp(n - 1, s.cols - 1); break;
      case 'd': s.cy = clamp(n - 1, s.rows - 1); break;
      case 'H': case 'f': s.cy = clamp(n - 1, s.rows - 1); s.cx = clamp((params[1] || 1) - 1, s.cols - 1); break;
      case 'J': {
        const m = params[0];
        if (m === 0) { eraseCells(row, col(), s.cols); for (let k = s.cy + 1; k < s.rows; k++) s.grid[k] = blankRow(s.cols); }
        else if (m === 1) { eraseCells(row, 0, col() + 1); for (let k = 0; k < s.cy; k++) s.grid[k] = blankRow(s.cols); }
        else { for (let k = 0; k < s.rows; k++) s.grid[k] = blankRow(s.cols); if (m === 3 && !s.alt) s.chunks = [{ id: s.nextId++, lines: [], html: null }]; }
        break;
      }
      case 'K': if (params[0] === 0) eraseCells(row, col(), s.cols); else if (params[0] === 1) eraseCells(row, 0, col() + 1); else eraseCells(row, 0, s.cols); break;
      case 'L': if (s.cy >= s.top && s.cy <= s.bottom) for (let k = 0; k < n; k++) { s.grid.splice(s.bottom, 1); s.grid.splice(s.cy, 0, blankRow(s.cols)); } break;
      case 'M': if (s.cy >= s.top && s.cy <= s.bottom) for (let k = 0; k < n; k++) { s.grid.splice(s.cy, 1); s.grid.splice(s.bottom, 0, blankRow(s.cols)); } break;
      case 'P': row.splice(col(), n); while (row.length < s.cols) row.push(BLANK); break;
      case '@': row.splice(col(), 0, ...Array(n).fill(BLANK)); row.length = s.cols; break;
      case 'X': eraseCells(row, col(), col() + n); break;
      case 'S': scrollUp(n); break;
      case 'T': scrollDown(n); break;
      case 'r': {
        const top = (params[0] || 1) - 1, bottom = (params[1] || s.rows) - 1;
        if (top < bottom && bottom < s.rows) { s.top = top; s.bottom = bottom; } else { s.top = 0; s.bottom = s.rows - 1; }
        s.cx = 0; s.cy = 0;
        break;
      }
      case 'h': if (arg.startsWith('?')) mode(params, true); break;
      case 'l': if (arg.startsWith('?')) mode(params, false); break;
      case 's': slot({ cx: col(), cy: s.cy }); break;
      case 'u': ({ cx: s.cx, cy: s.cy } = s.alt ? s.altSaved : s.saved); break;
      case 'n': if (params[0] === 6) reply(`\x1b[${s.cy + 1};${col() + 1}R`); else if (params[0] === 5) reply('\x1b[0n'); break;
      case 'c': reply(arg.startsWith('>') ? '\x1b[>0;0;0c' : '\x1b[?62;c'); break;
    }
  };
  s.feed = (text) => {
    text = s.pending + text; s.pending = '';
    for (let i = 0; i < text.length; i++) {
      const cp = text.codePointAt(i);
      const c = String.fromCodePoint(cp);
      if (c === '\x1b') {
        const rest = text.slice(i);
        if (rest.length < 256 && INCOMPLETE.test(rest)) { s.pending = rest; break; }
        const m = SEQUENCE.exec(rest);
        if (!m) continue;
        i += m[0].length - 1;
        if (m[2] !== undefined) csi(m[1], m[2]);
        else if (m[0] === '\x1b7') slot({ cx: col(), cy: s.cy });
        else if (m[0] === '\x1b8') ({ cx: s.cx, cy: s.cy } = s.alt ? s.altSaved : s.saved);
        else if (m[0] === '\x1bM') reverseLf();
        else if (m[0] === '\x1bD') lf();
        else if (m[0] === '\x1bE') { s.cx = 0; lf(); }
        else if (m[0] === '\x1b(0') s.graphics = true;
        else if (m[0] === '\x1b(B') s.graphics = false;
        else if (m[0] === '\x1bc') { s.st = {}; s.css = ''; s.graphics = false; leaveAlt(); csi('2', 'J'); s.cx = s.cy = 0; }
        continue;
      }
      if (c === '\n' || c === '\x0b' || c === '\x0c') lf();
      else if (c === '\r') s.cx = 0;
      else if (c === '\b') s.cx = Math.max(0, col() - 1);
      else if (c === '\t') s.cx = Math.min(s.cols - 1, ((col() >> 3) << 3) + 8);
      else if (c < ' ' || c === '\x7f' || (cp >= 0x300 && cp <= 0x36f) || (cp >= 0x200b && cp <= 0x200f) || cp === 0xfe0f) continue;
      else { put(c); if (wide(cp)) put(''); i += c.length - 1; }
    }
  };
  s.resize = (c, r) => {
    const fit = (grid) => { for (const row of grid) { if (row.length > c) row.length = c; else while (row.length < c) row.push(BLANK); } while (grid.length < r) grid.push(blankRow(c)); };
    fit(s.grid);
    while (s.grid.length > r) { if (!s.alt && s.cy >= r) { pushHistory(s.grid.shift()); s.cy--; } else s.grid.pop(); }
    if (s.alt) { fit(s.alt.grid); s.alt.grid.length = r; s.alt.cy = clamp(s.alt.cy, r - 1); }
    s.cols = c; s.rows = r; s.top = 0; s.bottom = r - 1;
    s.cx = Math.min(s.cx, c); s.cy = clamp(s.cy, r - 1);
  };
  return s;
}

// One screen row as runs of equal style; the cursor's cell is drawn as its own span.
function Line({ cells, cursor }) {
  const out = [];
  for (let i = 0; i < cells.length;) {
    const css = cells[i][1];
    if (i === cursor) { out.push(html`<span class="term-cursor" style=${css}>${cells[i][0] || ' '}</span>`); i++; continue; }
    let j = i, text = '';
    while (j < cells.length && j !== cursor && cells[j][1] === css) text += cells[j++][0];
    out.push(html`<span style=${css}>${text}</span>`);
    i = j;
  }
  return html`<div>${out.length ? out : '\u200b'}</div>`;
}

function Pane({ id, onExit }) {
  const box = useRef(null);
  const probe = useRef(null);
  const send = useRef(() => {});
  const term = useRef(null);
  const grid = useRef(null);
  const pressed = useRef(null); // the mouse button held down, if any
  const lastCell = useRef('');
  const stick = useRef(true); // follow new output until the user scrolls up
  const [, tick] = useState(0);
  const [state, setState] = useState('connecting');
  useEffect(() => {
    // How many columns and rows fit: the probe is ten characters wide and one line high.
    const measure = () => {
      const el = box.current, p = probe.current.getBoundingClientRect(), cs = getComputedStyle(el);
      const w = el.clientWidth - parseFloat(cs.paddingLeft) - parseFloat(cs.paddingRight);
      const h = el.clientHeight - parseFloat(cs.paddingTop) - parseFloat(cs.paddingBottom);
      return [Math.max(20, Math.floor(w / (p.width / 10))), Math.max(5, Math.floor(h / p.height))];
    };
    const [cols, rows] = measure();
    const raw = (text) => ws.readyState === 1 && ws.send(`i${text}`);
    const view = screen(cols, rows, raw);
    term.current = view;
    const decoder = new TextDecoder();
    const ws = new WebSocket(`${location.protocol === 'https:' ? 'wss' : 'ws'}://${location.host}/api/terminals/${id}/socket?size=${cols}x${rows}`);
    ws.binaryType = 'arraybuffer';
    let frame = 0;
    ws.onopen = () => setState('open');
    ws.onmessage = (e) => {
      view.feed(decoder.decode(e.data, { stream: true }));
      cancelAnimationFrame(frame);
      frame = requestAnimationFrame(() => tick((n) => n + 1));
    };
    ws.onclose = () => { setState('closed'); onExit?.(id); };
    send.current = (text) => { stick.current = true; raw(text); }; // typing jumps back to the end
    const watch = new ResizeObserver(() => {
      const [c, r] = measure();
      if (c === view.cols && r === view.rows) return;
      view.resize(c, r);
      if (ws.readyState === 1) ws.send(`r${c}x${r}`);
      tick((n) => n + 1);
    });
    watch.observe(box.current);
    box.current.focus();
    return () => { send.current = () => {}; ws.onclose = null; ws.close(); watch.disconnect(); cancelAnimationFrame(frame); };
  }, [id]);
  // After each draw (the new height is only known now), follow the output unless the user scrolled up.
  useEffect(() => { const el = box.current; if (el && stick.current) el.scrollTop = el.scrollHeight; });
  const onKey = (e) => {
    if (e.metaKey || (e.ctrlKey && e.shiftKey) || ['Shift', 'Control', 'Alt', 'Meta'].includes(e.key)) return;
    let data = KEYS[e.key];
    if (CURSOR_KEYS[e.key]) data = `\x1b${term.current?.appKeys ? 'O' : '['}${CURSOR_KEYS[e.key]}`;
    else if (e.key === 'Tab' && e.shiftKey) data = '\x1b[Z';
    else if (!data && e.ctrlKey && /^[a-z]$/i.test(e.key)) data = String.fromCharCode(e.key.toLowerCase().charCodeAt(0) - 96);
    else if (!data && e.ctrlKey && e.key === ' ') data = '\0';
    else if (!data && e.key.length === 1 && !e.ctrlKey) data = (e.altKey ? '\x1b' : '') + e.key;
    if (!data) return;
    e.preventDefault();
    send.current(data);
  };
  const onPaste = (e) => {
    e.preventDefault();
    const text = e.clipboardData.getData('text');
    send.current(term.current?.bracketed ? `\x1b[200~${text}\x1b[201~` : text);
  };
  // Mouse: programs that ask for it (lazygit, vim, less -R...) get clicks, drags and the wheel. Holding Shift
  // selects text instead, as in other terminals. On the alternate screen without mouse mode the wheel sends arrows.
  const cell = (e) => {
    const g = grid.current.getBoundingClientRect(), p = probe.current.getBoundingClientRect(), v = term.current;
    return [Math.max(1, Math.min(v.cols, Math.floor((e.clientX - g.left) / (p.width / 10)) + 1)), Math.max(1, Math.min(v.rows, Math.floor((e.clientY - g.top) / p.height) + 1))];
  };
  const report = (e, button, release = false) => {
    const [x, y] = cell(e);
    const mods = (e.altKey ? 8 : 0) + (e.ctrlKey ? 16 : 0);
    send.current(term.current.mouseSgr ? `\x1b[<${button + mods};${x};${y}${release ? 'm' : 'M'}`
      : `\x1b[M${String.fromCharCode(32 + (release ? 3 : button) + mods, 32 + Math.min(x, 223), 32 + Math.min(y, 223))}`);
  };
  const onMouseDown = (e) => {
    if (e.shiftKey && e.button === 0) {
      // Shift+click would extend the old selection; put the anchor under the pointer so a new one starts here.
      const at = document.caretPositionFromPoint?.(e.clientX, e.clientY);
      const range = at ? document.createRange() : document.caretRangeFromPoint?.(e.clientX, e.clientY);
      if (at) range.setStart(at.offsetNode, at.offset);
      if (range) { range.collapse(true); const sel = getSelection(); sel.removeAllRanges(); sel.addRange(range); }
      return;
    }
    if (!term.current?.mouse) return;
    e.preventDefault();
    box.current.focus();
    pressed.current = e.button;
    report(e, e.button);
    document.addEventListener('mouseup', (up) => { if (pressed.current !== null) report(up, pressed.current, true); pressed.current = null; }, { once: true });
  };
  const onMouseMove = (e) => {
    const mode = term.current?.mouse;
    if (!mode || e.shiftKey || mode === 1000 || (mode === 1002 && pressed.current === null)) return;
    const key = cell(e).join();
    if (key === lastCell.current) return;
    lastCell.current = key;
    report(e, 32 + (pressed.current ?? 3));
  };
  const onWheel = (e) => {
    const v = term.current;
    if (!v || e.shiftKey || (!v.mouse && !v.alt)) return;
    e.preventDefault();
    const up = e.deltaY < 0;
    if (v.mouse) report(e, up ? 64 : 65);
    else for (let k = 0; k < 3; k++) send.current(`\x1b${v.appKeys ? 'O' : '['}${up ? 'A' : 'B'}`);
  };
  const view = term.current;
  return html`<div class=${cx('term-screen', state !== 'open' && 'off')} ref=${box} tabIndex="0" role="textbox" aria-multiline="true" aria-label="Terminal"
    onScroll=${(e) => { const el = e.currentTarget; stick.current = el.scrollHeight - el.scrollTop - el.clientHeight < 8; }}
    onKeyDown=${onKey} onPaste=${onPaste} onMouseDown=${onMouseDown} onMouseMove=${onMouseMove} onWheel=${onWheel}
    onContextMenu=${(e) => { if (term.current?.mouse && !e.shiftKey) e.preventDefault(); }}>
    <div class="term-probe" ref=${probe} aria-hidden="true">MMMMMMMMMM</div>
    ${view && !view.alt && view.chunks.map((c) => html`<div key=${c.id} dangerouslySetInnerHTML=${{ __html: c.html ??= c.lines.join('') }}></div>`)}
    ${view && html`<pre ref=${grid}>${view.grid.map((cells, i) => html`<${Line} key=${i} cells=${cells} cursor=${i === view.cy && view.cursor && state === 'open' ? Math.min(view.cx, view.cols - 1) : null} />`)}</pre>`}
  </div>`;
}

export function TerminalScreen() {
  const [tabs, setTabs] = useState(null);
  const [current, setCurrent] = useState(null);
  useEffect(() => {
    api('/api/terminals').then(async (list) => {
      if (!list.length) list = [await api('/api/terminals', { method: 'POST', body: {} })];
      setTabs(list); setCurrent(list[0].id);
    }).catch((e) => { toast(e.message); setTabs([]); });
  }, []);
  const add = async () => {
    try {
      const session = await api('/api/terminals', { method: 'POST', body: {} });
      setTabs((t) => [...t, session]); setCurrent(session.id);
    } catch (e) { toast(e.message); }
  };
  const gone = (id) => setTabs((t) => {
    const rest = t.filter((x) => x.id !== id);
    setCurrent((c) => (c === id ? rest[rest.length - 1]?.id ?? null : c));
    return rest;
  });
  const close = async (id) => { await api(`/api/terminals/${id}`, { method: 'DELETE' }).catch(() => {}); gone(id); };
  if (!tabs) return html`<div class="term"></div>`;
  return html`<div class="term">
    <div class="fm-bar" role="tablist" aria-label="Terminals">
      ${tabs.map((t) => html`<span key=${t.id} class=${cx('term-tab', t.id === current && 'on')}>
        <button role="tab" aria-selected=${t.id === current} onClick=${() => setCurrent(t.id)}><${Icon} name="terminal" size=${14} />Terminal ${t.number}</button>
        <button class="ib" aria-label=${`Close terminal ${t.number}`} onClick=${() => close(t.id)}><${Icon} name="close" size=${12} /></button></span>`)}
      <button class="ib" aria-label="New terminal" title="New terminal" onClick=${add}><${Icon} name="plus" /></button>
    </div>
    ${current ? tabs.map((t) => t.id === current && html`<${Pane} key=${t.id} id=${t.id} onExit=${gone} />`)
      : html`<div class="side-empty" style="margin: auto">No terminals open.<button class="btn btn-g btn-sm" onClick=${add}>New terminal</button></div>`}
  </div>`;
}
