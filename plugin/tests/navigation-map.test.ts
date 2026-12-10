import { afterEach, expect, it, vi } from 'vitest';
import { inflateSync } from 'node:zlib';
import { g2ImageUrl } from '../src/g2-image';
import { NavigationMapRenderer, NAV_MAP_WIDTH, NAV_MAP_HEIGHT } from '../src/navigation-map';
import type { NavigationState } from '../src/types';

afterEach(() => vi.restoreAllMocks());

it('keeps drawing the HUD route and live position when street tiles are unavailable', async () => {
  const ctx = {
    beginPath: vi.fn(), moveTo: vi.fn(), lineTo: vi.fn(), stroke: vi.fn(),
    arc: vi.fn(), fill: vi.fn(), fillRect: vi.fn(), drawImage: vi.fn(),
    save: vi.fn(), restore: vi.fn(), fillText: vi.fn(),
    getImageData: () => ({ data: new Uint8ClampedArray(NAV_MAP_WIDTH * NAV_MAP_HEIGHT * 4) }),
  };
  vi.spyOn(HTMLCanvasElement.prototype, 'getContext')
    .mockReturnValue(ctx as unknown as CanvasRenderingContext2D);
  const showOnGlasses = vi.fn();
  const renderer = new NavigationMapRenderer(showOnGlasses);
  const position = { latitude: 37.7955, longitude: -122.3937 };
  const active: NavigationState = {
    type: 'navigation_state', navigationId: 'test', status: 'active',
    label: 'Ferry Building', mode: 'walk', routeRevision: 1, position,
    path: [position, { latitude: 37.7956, longitude: -122.3939 }],
  };

  renderer.update(active);
  showOnGlasses.mockClear();
  ctx.arc.mockClear();
  ctx.lineTo.mockClear();
  await renderer.setViewport({ type: 'navigation_map', navigationId: 'test', routeRevision: 1, map: null });

  expect(renderer.live.hidden).toBe(false);
  expect(renderer.live.getAttribute('aria-label')).toMatch(/(?:Route diagram|路线示意) · Google Maps/);
  expect(showOnGlasses).toHaveBeenLastCalledWith(g2ImageUrl(NAV_MAP_WIDTH, NAV_MAP_HEIGHT));
  expect(ctx.lineTo).toHaveBeenCalled();
  const center = [NAV_MAP_WIDTH / 2, NAV_MAP_HEIGHT / 2, 5, 0, 2 * Math.PI];
  expect(ctx.arc).toHaveBeenCalledWith(...center);
  expect(ctx.drawImage).not.toHaveBeenCalled();

  ctx.arc.mockClear();
  renderer.update({ ...active, status: 'waiting', path: undefined, position: undefined });
  expect(renderer.live.hidden).toBe(false);
  expect(ctx.arc).not.toHaveBeenCalledWith(...center);
  renderer.update({ ...active, status: 'stopped' });
  expect(renderer.live.hidden).toBe(true);
  expect(showOnGlasses).toHaveBeenLastCalledWith(null);
});

it('packs grayscale pixels with 4-bit samples in the PNG sent to the G2', () => {
  const rgba = new Uint8ClampedArray([
    255, 255, 255, 255, 0, 255, 0, 255, 0, 0, 255, 255,
    255, 255, 255, 0, 255, 255, 255, 128, 0, 0, 0, 255,
  ]);
  const png = Buffer.from(g2ImageUrl(3, 2, rgba).split(',')[1], 'base64');
  expect([png.readUInt32BE(16), png.readUInt32BE(20), png[24], png[25]]).toEqual([3, 2, 4, 0]);
  expect(png.toString('ascii', 37, 41)).toBe('IDAT');
  const data = inflateSync(png.subarray(41, 41 + png.readUInt32BE(33)));
  expect([...data]).toEqual([0, 0xfb, 0x10, 0, 0x08, 0x00]);
});
