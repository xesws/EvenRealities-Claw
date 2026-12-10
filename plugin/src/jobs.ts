import { t } from './strings';
import type { JobActions, JobRequest } from './types';

export class JobPanel {
  private details = document.createElement('details');
  private rows = document.createElement('ul');
  private result = document.createElement('pre');
  private more = document.createElement('button');
  private offset: number | null = null;
  private generation = 0;
  private selection = 0;

  constructor(private root: HTMLElement, private request: JobRequest) {
    const title = document.createElement('summary');
    title.textContent = t.jobs;
    this.more.textContent = t.moreSessions;
    this.more.hidden = true;
    this.more.onclick = () => { if (this.offset !== null) void this.load(this.offset); };
    this.details.append(title, this.rows, this.more, this.result);
    root.append(this.details);
    this.details.ontoggle = () => { if (this.details.open) void this.load(0); };
  }

  update(available: boolean): void {
    this.root.hidden = !available;
    if (!available) {
      this.generation++;
      this.selection++;
      this.details.open = false;
      this.rows.replaceChildren();
      this.result.replaceChildren();
      this.more.hidden = true;
    } else if (this.details.open) {
      void this.load(0);
    }
  }

  private async load(offset: number): Promise<void> {
    const generation = ++this.generation;
    try {
      const page = await this.request('list', '', offset);
      if (generation !== this.generation) return;
      if (offset === 0) this.rows.replaceChildren();
      for (const job of page.items) {
        const row = document.createElement('li');
        const open = document.createElement('button');
        open.textContent = `T${job.turn} · ${job.status} · ${job.title}`;
        open.onclick = () => void this.open(job.id);
        row.append(open);
        this.rows.append(row);
      }
      if (!this.rows.children.length) this.rows.textContent = t.noJobs;
      this.offset = page.nextOffset;
      this.more.hidden = this.offset === null;
    } catch {
      if (generation === this.generation) this.result.textContent = t.jobError;
    }
  }

  private async open(id: string): Promise<void> {
    const selection = ++this.selection;
    try {
      const job = await this.request('open', id);
      if (selection !== this.selection) return;
      this.result.textContent = job.result || job.status;
      if (job.delivered) {
        const download = document.createElement('button');
        download.textContent = t.jobDownload;
        download.onclick = async () => {
          download.disabled = true;
          try {
            await this.download(id, selection);
          } catch {
            if (selection === this.selection) download.textContent = t.retrySessions;
          } finally {
            download.disabled = false;
          }
        };
        this.result.append(document.createElement('br'), download);
      }
    } catch {
      if (selection === this.selection) this.result.textContent = t.jobError;
    }
  }

  private async download(id: string, selection: number): Promise<void> {
    const chunks: ArrayBuffer[] = [];
    let offset = 0;
    let chunk: JobActions['artifact'];
    do {
      chunk = await this.request('artifact', id, offset);
      if (selection !== this.selection) return;
      const bytes = Uint8Array.from(atob(chunk.bytes), c => c.charCodeAt(0));
      offset += bytes.length;
      if (!bytes.length || offset > 32 * 1024 * 1024) throw new Error('Invalid delivery');
      chunks.push(bytes.buffer);
    } while (chunk.more);
    const url = URL.createObjectURL(new Blob(chunks, { type: 'application/zip' }));
    const link = document.createElement('a');
    link.href = url;
    link.download = `codex-${id.slice(0, 8)}.zip`;
    document.body.append(link);
    link.click();
    link.remove();
    window.setTimeout(() => URL.revokeObjectURL(url), 60000);
  }
}
