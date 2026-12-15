// The Remote connection screen: make tokens for other PCs, see who is connected, start a chat on one, get the program.
import { html, useState, useEffect, store, cx, copyText, api, toast } from './lib.js';
import { Icon } from './icons.js';
import { confirm } from './ui.js';
import { newChat, targets, defaultTarget } from './actions.js';

const when = (t) => (t ? new Date(t * 1000).toLocaleString() : 'never');

export function RemoteScreen() {
  const [data, setData] = useState({ tokens: [], downloads: {} });
  const [label, setLabel] = useState('');
  const [fresh, setFresh] = useState(null); // the token just made: shown once
  const load = async () => { try { setData(await api('/api/remote')); } catch { /* the next poll retries */ } };
  useEffect(() => { load(); const timer = setInterval(load, 3000); return () => clearInterval(timer); }, []);
  const create = async () => {
    try { setFresh(await api('/api/remote', { method: 'POST', body: { label } })); setLabel(''); load(); }
    catch (e) { toast(e.message); }
  };
  const revoke = (t) => confirm({ title: `Revoke ${t.label}?`, danger: true, action: 'Revoke',
    body: 'The other PC is disconnected now and its token stops working for good.',
    onConfirm: async () => { try { await api(`/api/remote/${t.id}`, { method: 'DELETE' }); if (fresh?.id === t.id) setFresh(null); load(); } catch (e) { toast(e.message); } } });
  const chatOn = (t) => {
    const agent = targets().find((x) => x.kind === 'agent' && x.value === defaultTarget()) || targets().find((x) => x.kind === 'agent');
    if (!agent) { toast('Add an agent first: remote tools only work in agent chats.'); return; }
    store.set({ draftText: `Work on the remote connection “${t.label}”: ` });
    newChat(agent.value);
  };
  return html`<div class="settings-main"><div class="settings-page">
    <div><h1>Remote connection</h1><p class="lead">Let an agent work on another PC. Run the small program there, give it this page’s address and a token, and pick a folder. It connects out to this server, so nothing opens on either side.</p></div>
    <section class="card add-card" aria-labelledby="h-rnew">
      <div><h2 id="h-rnew" class="h2">Create a token</h2><p class="sub">One per PC. Anyone holding it can connect a PC as this label until you revoke it. Agents see the tools in new chats.</p></div>
      <div style="display: flex; gap: 8px; flex-wrap: wrap"><label for="rl" class="sr">Label</label>
        <input id="rl" class="inp" style="flex: 1; min-width: 200px" placeholder="work laptop" maxlength="60" value=${label} onInput=${(e) => setLabel(e.target.value)} onKeyDown=${(e) => e.key === 'Enter' && label.trim() && create()} />
        <button class="btn" disabled=${!label.trim()} onClick=${create}><${Icon} name="plus" />Create token</button></div>
      ${fresh && html`<div class="env-snippet"><div style="flex: 1; min-width: 0"><div class="sub">Token for ${fresh.label}. It is shown only now; copy it.</div><pre class="mono" style="white-space: pre-wrap; word-break: break-all">${fresh.token}</pre></div>
        <button class="btn btn-sm" onClick=${() => copyText(fresh.token)}><${Icon} name="copy" size=${14} />Copy</button></div>`}
    </section>
    <section class="ssec" style="gap: 10px">
      <h2 class="h3">Connections</h2>
      ${data.tokens.length === 0 ? html`<div class="card empty-card">No tokens yet.</div>` : html`<div class="card">${data.tokens.map((t, i) => html`<div key=${t.id}>
        ${i > 0 && html`<div class="hr"></div>`}
        <div class="prov-row">
          <div style="flex: 1; min-width: 0">
            <div class="prov-name"><span>${t.label}</span><span class=${cx('pill', t.online && 'ok')}>${t.online ? 'Connected' : 'Offline'}</span></div>
            <div class="prov-sub">${t.online ? html`<span class="mono">${t.hostname}</span> · ${t.os} · works in <span class="mono">${t.workspace}</span>` : 'Not connected'}</div>
            <div class="prov-sub">Created ${when(t.created_at)} · last used ${when(t.last_used)}</div>
          </div>
          ${t.online && html`<button class="btn" onClick=${() => chatOn(t)}><${Icon} name="new-chat" />New chat</button>`}
          <button class="btn btn-g" style="color: var(--bad)" onClick=${() => revoke(t)}>Revoke</button>
        </div></div>`)}</div>`}
    </section>
    <section class="card add-card" aria-labelledby="h-rget">
      <div><h2 id="h-rget" class="h2">Get the program</h2><p class="sub">No installer. Run it, paste <span class="mono">${location.origin}</span> and the token, then choose a folder. Type w to change the folder, q to quit.</p></div>
      <div style="display: flex; gap: 8px; flex-wrap: wrap">${[['remote.exe', 'Windows (remote.exe)'], ['remote', 'Linux (remote)']].map(([name, text]) => data.downloads[name]
        ? html`<a key=${name} class="btn" href=${`/api/remote/download/${name}`} download=${name}><${Icon} name="download" />${text}</a>`
        : html`<button key=${name} class="btn" disabled title="This server has no build of it"><${Icon} name="download" />${text}</button>`)}</div>
    </section>
  </div></div>`;
}
