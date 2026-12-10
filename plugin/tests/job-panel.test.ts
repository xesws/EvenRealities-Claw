import { expect, it, vi } from 'vitest';
import { JobPanel } from '../src/jobs';
import { t } from '../src/strings';
import type { JobActions, JobRequest } from '../src/types';

it('opens a device job, renders the result as text, and clears it on disconnect', async () => {
  const root = document.createElement('section');
  const replies: JobActions = {
    list: { items: [{ id: 'id', title: '<b>test</b>', turn: 2, status: 'complete' }], nextOffset: null },
    open: { result: '<script>answer</script>', status: 'complete', delivered: 1 },
    artifact: { bytes: btoa('x'), more: false },
  };
  const request: JobRequest = async action => replies[action];
  const panel = new JobPanel(root, request);
  panel.update(true);
  root.querySelector('details')!.open = true;
  await vi.waitFor(() => expect(root.querySelector('li button')?.textContent).toContain('<b>test</b>'));
  root.querySelector('li button')!.dispatchEvent(new Event('click'));
  await vi.waitFor(() => expect(root.querySelector('pre button')?.textContent).toBe(t.jobDownload));
  expect(root.querySelector('script')).toBeNull();
  panel.update(false);
  expect(root.hidden).toBe(true);
  expect(root.querySelector('pre')?.textContent).toBe('');
});
