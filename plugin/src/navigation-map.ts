import type { NavigationMap, NavigationPoint, NavigationState } from './types';
import { lang } from './strings';
import { g2ImageUrl, luminance } from './g2-image';

export const NAV_MAP_WIDTH = 256;
export const NAV_MAP_HEIGHT = 128;
export const NAV_MAP_X = 320;
export const NAV_MAP_Y = 74;

interface Pixel {
  x: number;
  y: number;
}

type Viewport = NonNullable<NavigationMap['map']>;
interface TileImage {
  x: number;
  y: number;
  image: HTMLImageElement;
}

export function worldPixel(point: NavigationPoint, zoom: number, tileSize: number): Pixel {
  const size = tileSize * 2 ** zoom;
  const radians = Math.max(-85.05112878, Math.min(85.05112878, point.latitude)) * Math.PI / 180;
  return {
    x: (point.longitude + 180) / 360 * size,
    y: (1 - Math.asinh(Math.tan(radians)) / Math.PI) * size / 2,
  };
}

function nearX(value: number, center: number, worldSize: number): number {
  return value + Math.round((center - value) / worldSize) * worldSize;
}

function mark(ctx: CanvasRenderingContext2D, pixel: Pixel, color: string, radius: number, outline = '#ffffff') {
  ctx.beginPath();
  ctx.arc(pixel.x, pixel.y, radius, 0, 2 * Math.PI);
  ctx.fillStyle = color;
  ctx.fill();
  ctx.lineWidth = 2;
  ctx.strokeStyle = outline;
  ctx.stroke();
}

function drawRoute(ctx: CanvasRenderingContext2D, route: NavigationPoint[], project: (point: NavigationPoint) => Pixel,
                   grayscale = false) {
  if (route.length < 2) return;
  ctx.beginPath();
  route.forEach((point, i) => {
    const pixel = project(point);
    if (i === 0) ctx.moveTo(pixel.x, pixel.y);
    else ctx.lineTo(pixel.x, pixel.y);
  });
  ctx.lineCap = 'round';
  ctx.lineJoin = 'round';
  ctx.lineWidth = 6;
  ctx.strokeStyle = grayscale ? '#000000' : '#fafcf9';
  ctx.stroke();
  ctx.lineWidth = 3;
  ctx.strokeStyle = grayscale ? '#bbbbbb' : '#1862b1';
  ctx.stroke();
}

function loadTile(tile: Viewport['tiles'][number]): Promise<TileImage | null> {
  if (typeof tile.data !== 'string' || tile.data.length > 700_000 || !/^[A-Za-z0-9+/=]+$/.test(tile.data)) {
    return Promise.resolve(null);
  }
  return new Promise(resolve => {
    const image = new Image();
    image.onload = () => resolve({ x: tile.x, y: tile.y, image });
    image.onerror = () => resolve(null);
    image.src = 'data:image/png;base64,' + tile.data;
  });
}

/** Draws Google tiles, route and device position in the exact viewport used on the glasses. */
export class NavigationMapRenderer {
  readonly live = document.createElement('canvas');
  readonly overview = document.createElement('canvas');
  private readonly hud = document.createElement('canvas');
  private viewport: Viewport | null = null;
  private generation = 0;
  private tiles: TileImage[] = [];
  private state: NavigationState | null = null;
  private route: NavigationPoint[] = [];
  private lastPosition: NavigationPoint | undefined;

  constructor(private readonly renderHudImage: (image: string | null) => void) {
    this.live.width = this.hud.width = NAV_MAP_WIDTH;
    this.live.height = this.hud.height = NAV_MAP_HEIGHT;
    this.overview.width = 320;
    this.overview.height = 160;
  }

  clear(): void {
    this.generation++;
    this.state = null;
    this.route = [];
    this.lastPosition = undefined;
    this.viewport = null;
    this.tiles = [];
    this.live.hidden = true;
    this.overview.hidden = true;
    this.renderHudImage(null);
  }

  update(state: NavigationState): void {
    if (this.state?.navigationId !== state.navigationId) this.clear();
    else if (this.state.routeRevision !== state.routeRevision) {
      this.generation++;
      this.viewport = null;
      this.tiles = [];
    }
    if (state.path) this.route = state.path;
    if (['error', 'stopped', 'arrived'].includes(state.status)) {
      this.clear();
      return;
    }
    this.state = state;
    this.draw();
  }

  async setViewport(message: NavigationMap): Promise<void> {
    if (message.navigationId !== this.state?.navigationId) return;
    if (message.routeRevision !== undefined && message.routeRevision !== this.state?.routeRevision) return;
    const version = ++this.generation;
    this.viewport = message.map;
    this.tiles = [];
    if (message.map === null) {
      this.draw();
      return;
    }
    const loaded = await Promise.all(message.map.tiles.slice(0, 12).map(loadTile));
    if (version !== this.generation) return;
    this.tiles = loaded.filter((entry): entry is TileImage => entry !== null);
    this.draw();
  }

  private draw(): void {
    const current = this.state;
    if (!current) return;
    // Do not leave a stale "you are here" marker on the map while fixes are missing.
    const position = current.status === 'active' || current.status === 'rerouting' ? current.position : undefined;
    if (position) this.lastPosition = position;
    const view = this.tiles.length ? this.viewport : null;
    this.live.hidden = !view && this.route.length < 2;
    if (!this.live.hidden) {
      const ctx = this.live.getContext('2d');
      if (!ctx) return;
      const zoom = view?.zoom ?? (current.mode === 'walk' ? 17 : 16);
      const tileSize = view?.tile_size ?? 256;
      const size = tileSize * 2 ** zoom;
      const center = view
        ? { x: view.origin_x + NAV_MAP_WIDTH / 2, y: view.origin_y + NAV_MAP_HEIGHT / 2 }
        : worldPixel(this.lastPosition ?? this.route[0], zoom, tileSize);
      const originX = center.x - NAV_MAP_WIDTH / 2;
      const originY = center.y - NAV_MAP_HEIGHT / 2;
      const toLocal = (point: NavigationPoint): Pixel => {
        const pixel = worldPixel(point, zoom, tileSize);
        return { x: nearX(pixel.x, center.x, size) - originX, y: pixel.y - originY };
      };
      ctx.fillStyle = '#e9ebe6';
      ctx.fillRect(0, 0, NAV_MAP_WIDTH, NAV_MAP_HEIGHT);
      for (const tile of this.tiles) {
        const tileX = nearX(tile.x * tileSize, center.x, size) - originX;
        ctx.drawImage(tile.image, tileX, tile.y * tileSize - originY, tileSize, tileSize);
      }
      const hud = this.hud.getContext('2d');
      if (hud && view) {
        const base = ctx.getImageData(0, 0, NAV_MAP_WIDTH, NAV_MAP_HEIGHT);
        for (let i = 0; i < base.data.length; i += 4) {
          // Keep the streets dim on the waveguide so the route and location stand out.
          const shade = Math.round((255 - luminance(base.data[i], base.data[i + 1], base.data[i + 2])) * 0.42);
          base.data[i] = base.data[i + 1] = base.data[i + 2] = shade;
        }
        hud.putImageData(base, 0, 0);
      } else if (hud) {
        hud.fillStyle = '#000000';
        hud.fillRect(0, 0, NAV_MAP_WIDTH, NAV_MAP_HEIGHT);
      }
      const diagram = lang === 'zh' ? '路线示意' : 'Route diagram';
      const paintGuidance = (canvas: CanvasRenderingContext2D, grayscale: boolean) => {
        const outline = grayscale ? '#000000' : '#ffffff';
        drawRoute(canvas, this.route, toLocal, grayscale);
        if (!view) mark(canvas, toLocal(this.route[this.route.length - 1]), grayscale ? '#dddddd' : '#1d2532', 4, outline);
        if (current.turnPosition && position) {
          mark(canvas, toLocal(current.turnPosition), grayscale ? '#999999' : '#bc5504', 4, outline);
        }
        if (position) mark(canvas, toLocal(position), grayscale ? '#ffffff' : '#1463b3', 5, outline);
        canvas.save();
        canvas.fillStyle = grayscale ? '#000000' : 'rgba(255,255,255,0.94)';
        canvas.fillRect(0, NAV_MAP_HEIGHT - 22, NAV_MAP_WIDTH, 22);
        canvas.fillStyle = grayscale ? '#dddddd' : '#17251f';
        canvas.font = '12px sans-serif';
        canvas.fillText('Google Maps', 5, NAV_MAP_HEIGHT - (view?.attribution ? 12 : 6));
        if (view?.attribution) {
          canvas.font = '9px sans-serif';
          canvas.fillText(view.attribution, 5, NAV_MAP_HEIGHT - 2, NAV_MAP_WIDTH - 10);
        } else if (!view) {
          canvas.textAlign = 'right';
          canvas.fillText(diagram, NAV_MAP_WIDTH - 5, NAV_MAP_HEIGHT - 6);
        }
        canvas.restore();
      };
      paintGuidance(ctx, false);
      if (hud) {
        paintGuidance(hud, true);
        const bitmap = hud.getImageData(0, 0, NAV_MAP_WIDTH, NAV_MAP_HEIGHT);
        this.renderHudImage(g2ImageUrl(NAV_MAP_WIDTH, NAV_MAP_HEIGHT, bitmap.data));
      }
      this.live.setAttribute('aria-label', view ? `Google Maps / ${view.attribution}` : `${diagram} · Google Maps`);
    } else {
      this.renderHudImage(null);
    }
    this.drawOverview(position);
  }

  private drawOverview(position: NavigationPoint | undefined): void {
    this.overview.hidden = this.route.length < 2;
    if (this.overview.hidden) return;
    const ctx = this.overview.getContext('2d');
    if (!ctx) return;
    const width = this.overview.width;
    const height = this.overview.height;
    const first = worldPixel(this.route[0], 0, 256);
    const project = (point: NavigationPoint): Pixel => {
      const pixel = worldPixel(point, 0, 256);
      return { x: nearX(pixel.x, first.x, 256), y: pixel.y };
    };
    let minX = first.x, maxX = first.x, minY = first.y, maxY = first.y;
    for (const point of this.route) {
      const {x, y} = project(point);
      minX = Math.min(x, minX); maxX = Math.max(x, maxX);
      minY = Math.min(y, minY); maxY = Math.max(y, maxY);
    }
    const scale = Math.min((width - 36) / Math.max(maxX - minX, 1e-7),
      (height - 36) / Math.max(maxY - minY, 1e-7));
    const toLocal = (point: NavigationPoint): Pixel => {
      const pixel = project(point);
      return { x: width / 2 + (pixel.x - (minX + maxX) / 2) * scale,
        y: height / 2 + (pixel.y - (minY + maxY) / 2) * scale };
    };
    ctx.fillStyle = '#e9ebe6';
    ctx.fillRect(0, 0, width, height);
    drawRoute(ctx, this.route, toLocal);
    mark(ctx, toLocal(this.route[this.route.length - 1]), '#1d2532', 4);
    if (position) mark(ctx, toLocal(position), '#1463b3', 5);
    ctx.fillStyle = '#17251f';
    ctx.font = '11px sans-serif';
    ctx.fillText('Google Maps', 7, height - 6);
  }
}
