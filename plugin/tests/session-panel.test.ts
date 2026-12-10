import { describe, expect, it, vi } from 'vitest';
import { SessionPanel } from '../src/sessions';
import { t } from '../src/strings';
import { SessionControlError } from '../src/ws';
import type { SessionAction, SessionPage } from '../src/types';

describe('phone session panel', () => {
  it('shows the current session and controls history, new, resume and end', async () => {
    const root = document.createElement('section');
    root.hidden = true;
    const first = { id: 'abcdef0123456789', title: '<b>草稿</b>', updated: 1760000000, archived: 0 };
    const second = { ...first, id: '123456789', title: '', archived: 0 };
    let page: SessionPage = { active: first, sessions: [], nextOffset: null };
    const request = vi.fn(async (action: SessionAction, id?: string): Promise<SessionPage> => {
      if (action === 'new') page = { ...page, active: second, sessions: [first] };
      if (action === 'resume' && id === first.id) page = { ...page, active: first, sessions: [second] };
      if (action === 'end' && id === first.id) page = { ...page, active: null, sessions: [first, second] };
      return page;
    });
    const panel = new SessionPanel(root, request, vi.fn());
    const element = <T extends HTMLElement>(name: string) => root.querySelector<T>(`[data-session="${name}"]`)!;
    expect(root.hidden).toBe(true);
    panel.setAvailable(true);
    await vi.waitFor(() => expect(element('title').textContent).toBe(first.title));
    expect(element('id').textContent).toBe('abcdef01');
    expect(root.querySelector('b')).toBeNull();

    element<HTMLButtonElement>('new').click();
    await vi.waitFor(() => expect(element('title').textContent).toBe(t.untitledSession));
    element<HTMLDetailsElement>('history').open = true;
    await vi.waitFor(() => expect(element('rows').querySelector('button')?.disabled).toBe(false));
    element('rows').querySelector('button')!.click();
    await vi.waitFor(() => expect(element('title').textContent).toBe(first.title));
    expect(request).toHaveBeenCalledWith('resume', first.id, 0);

    element<HTMLButtonElement>('end').click();
    await vi.waitFor(() => expect(element('title').textContent).toBe(t.noActiveSession));
    expect(request).toHaveBeenCalledWith('end', first.id, 0);
    expect(element('end').hidden).toBe(true);
  });

  it('offers retry after an unavailable session list', async () => {
    const root = document.createElement('section');
    const request = vi.fn<() => Promise<SessionPage>>()
      .mockRejectedValueOnce(new SessionControlError('unavailable'))
      .mockResolvedValueOnce({ active: null, sessions: [], nextOffset: null });
    const panel = new SessionPanel(root, request, vi.fn());
    panel.setAvailable(true);
    const retry = root.querySelector<HTMLButtonElement>('[data-session="retry"]')!;
    await vi.waitFor(() => expect(retry.hidden).toBe(false));
    retry.click();
    await vi.waitFor(() => expect(retry.hidden).toBe(true));
    expect(request).toHaveBeenCalledTimes(2);
  });
});
