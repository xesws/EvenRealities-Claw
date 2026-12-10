import type { NavigationFix } from './types';

type Stop = () => void | Promise<void>;
export type LocationSource = (fix: (sample: NavigationFix) => void, denied: () => void) => Promise<Stop | null>;

/** Serialize watch changes, and discard callbacks as soon as their request is superseded. */
export class NavigationTracker {
  private navigationId: string | null = null;
  private generation = 0;
  private queue: Promise<void> = Promise.resolve();
  private release: Stop | null = null;

  constructor(
    private readonly source: LocationSource,
    private readonly sendFix: (id: string, fix: NavigationFix) => void,
    private readonly report: (id: string, ok: boolean) => void,
  ) {}

  update(id: string, active: boolean): void {
    if (active && this.navigationId === id) return;
    if (!active && this.navigationId !== id) return;
    this.navigationId = active ? id : null;
    const generation = ++this.generation;
    this.queue = this.queue.catch(() => undefined).then(async () => {
      const releasePrevious = this.release;
      this.release = null;
      if (releasePrevious) await Promise.resolve().then(releasePrevious).catch(() => undefined);
      if (generation !== this.generation || !active) return;

      let armed = false;
      let denied = false;
      let firstFix: NavigationFix | undefined;
      let release: Stop | null = null;
      let lastSent = -Infinity;
      const send = (fix: NavigationFix) => {
        const now = Date.now();
        if (now - lastSent < 500) return;
        lastSent = now;
        this.sendFix(id, fix);
      };
      try {
        release = await this.source(
          fix => {
            if (generation !== this.generation || denied) return;
            if (armed) send(fix);
            else firstFix = fix;
          },
          () => {
            if (generation !== this.generation || denied) return;
            denied = true;
            this.report(id, false);
            this.stop();
          },
        );
      } catch {
        release = null;
      }
      if (generation !== this.generation || denied) {
        await release?.();
        return;
      }
      this.release = release;
      this.report(id, release !== null);
      if (!release) {
        this.navigationId = null;
        return;
      }
      armed = true;
      if (firstFix) send(firstFix);
    });
  }

  stop(): void {
    if (this.navigationId !== null) this.update(this.navigationId, false);
  }
}
