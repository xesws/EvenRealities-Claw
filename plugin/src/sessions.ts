import { lang, t } from './strings';
import type { SessionAction, SessionEntry, SessionPage } from './types';
import { SessionControlError } from './ws';

type SessionRequest = (action: SessionAction, id?: string, offset?: number) => Promise<SessionPage>;

export class SessionPanel {
  private readonly activeTitle: HTMLElement;
  private readonly activeId: HTMLElement;
  private readonly history: HTMLDetailsElement;
  private readonly rows: HTMLElement;
  private readonly empty: HTMLElement;
  private readonly status: HTMLElement;
  private readonly end: HTMLButtonElement;
  private readonly more: HTMLButtonElement;
  private readonly retry: HTMLButtonElement;
  private readonly date = new Intl.DateTimeFormat(lang, { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit' });
  private page: SessionPage | null = null;
  private generation = 0;
  private available = false;
  private pending = false;
  private refreshQueued = false;

  constructor(private readonly root: HTMLElement, private readonly request: SessionRequest,
              private readonly unsupported: () => void) {
    root.innerHTML = `
      <div class="session-current">
        <div class="session-current-text">
          <div class="session-label">${t.currentSession}</div>
          <strong data-session="title" aria-live="polite">${t.sessionLoading}</strong>
          <code data-session="id" hidden></code>
        </div>
        <button type="button" class="session-new" data-session="new">${t.newSession}</button>
      </div>
      <div class="session-feedback">
        <p data-session="status" role="status" hidden></p>
        <button type="button" data-session="retry" hidden>${t.retrySessions}</button>
      </div>
      <details data-session="history">
        <summary>${t.sessionHistory}</summary>
        <div class="session-history-actions">
          <button type="button" data-session="end" hidden>${t.endSession}</button>
        </div>
        <p class="hint session-empty" data-session="empty" hidden>${t.noSessionHistory}</p>
        <ul data-session="rows"></ul>
        <button type="button" class="session-more" data-session="more" hidden>${t.moreSessions}</button>
      </details>`;
    const pick = <T extends HTMLElement>(name: string): T => {
      const element = root.querySelector<T>(`[data-session="${name}"]`);
      if (!element) throw new Error(`Missing session element: ${name}`);
      return element;
    };
    this.activeTitle = pick('title');
    this.activeId = pick('id');
    this.history = pick('history');
    this.rows = pick('rows');
    this.empty = pick('empty');
    this.status = pick('status');
    this.end = pick('end');
    this.more = pick('more');
    this.retry = pick('retry');

    pick('new').addEventListener('click', () => void this.load('new'));
    this.end.addEventListener('click', () => {
      if (this.page?.active) void this.load('end', this.page.active.id);
    });
    this.more.addEventListener('click', () => {
      const next = this.page?.nextOffset;
      if (next != null) void this.load('list', '', next);
    });
    this.retry.addEventListener('click', () => this.refresh());
    this.history.addEventListener('toggle', () => {
      if (this.history.open) this.refresh();
    });
  }

  setAvailable(available: boolean): void {
    if (this.available === available) return;
    this.available = available;
    this.root.hidden = !available;
    this.generation++;
    this.pending = false;
    this.refreshQueued = false;
    if (available) {
      void this.load('list');
    } else {
      this.page = null;
      this.history.open = false;
      this.render();
    }
  }

  refresh(onlyIfEmpty = false): void {
    if (!this.available || (onlyIfEmpty && this.page?.active)) return;
    if (this.pending) this.refreshQueued = true;
    else void this.load('list');
  }

  private async load(action: SessionAction, id = '', offset = 0): Promise<void> {
    if (this.pending || !this.available) return;
    const generation = this.generation;
    this.pending = true;
    this.setStatus(!this.page ? t.sessionLoading : '');
    this.setBusy(true);
    try {
      const result = await this.request(action, id, offset);
      if (generation !== this.generation) return;
      if (offset && this.page) {
        const entries = new Map([...this.page.sessions, ...result.sessions].map(entry => [entry.id, entry]));
        if (result.active) entries.delete(result.active.id);
        result.sessions = [...entries.values()];
      }
      this.page = result;
      this.render();
      this.setStatus('');
    } catch (error) {
      if (generation !== this.generation) return;
      const code = error instanceof SessionControlError ? error.code : 'unavailable';
      if (code === 'unsupported') this.unsupported();
      else if (code === 'busy') this.setStatus(t.sessionBusy);
      else this.setStatus(code === 'session_unavailable' ? t.sessionGone : t.sessionUnavailable, true);
    } finally {
      if (generation === this.generation) {
        this.pending = false;
        this.setBusy(false);
        if (this.refreshQueued) {
          this.refreshQueued = false;
          this.refresh();
        }
      }
    }
  }

  private render(): void {
    const active = this.page?.active;
    this.activeTitle.textContent = active ? active.title || t.untitledSession :
      this.page ? t.noActiveSession : t.sessionLoading;
    this.activeId.hidden = !active;
    this.activeId.textContent = active?.id.slice(0, 8) ?? '';
    this.activeId.title = active?.id ?? '';
    this.end.hidden = !active;
    this.more.hidden = this.page?.nextOffset == null;
    this.empty.hidden = !this.page || this.page.sessions.length !== 0;
    this.rows.replaceChildren(...(this.page?.sessions.map(entry => this.row(entry)) ?? []));
  }

  private row(entry: SessionEntry): HTMLElement {
    const row = document.createElement('li');
    const label = document.createElement('div');
    const title = document.createElement('span');
    title.className = 'session-row-title';
    title.textContent = entry.title || t.untitledSession;
    const meta = document.createElement('time');
    const date = new Date(entry.updated * 1000);
    meta.dateTime = date.toISOString();
    meta.textContent = this.date.format(date);
    const resume = document.createElement('button');
    resume.type = 'button';
    resume.textContent = t.resumeSession;
    resume.setAttribute('aria-label', `${t.resumeSession} ${title.textContent}`);
    resume.addEventListener('click', () => void this.load('resume', entry.id));
    label.append(title, meta);
    row.append(label, resume);
    return row;
  }

  private setBusy(busy: boolean): void {
    this.root.setAttribute('aria-busy', String(busy));
    this.root.querySelectorAll('button').forEach(button => { button.disabled = busy; });
  }

  private setStatus(text: string, retry = false): void {
    this.status.hidden = !text;
    this.status.textContent = text;
    this.retry.hidden = !retry;
  }
}
