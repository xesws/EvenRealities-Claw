import { lang } from './strings';
import { NavigationMapRenderer } from './navigation-map';
import type { NearbyPlace, NavigationChoices, NavigationMap, NavigationMode, NavigationRequest, NavigationState } from './types';

const messages = {
  zh: {
    title: '导航',
    destination: '输入目的地',
    walk: '步行',
    bicycle: '骑行',
    start: '开始导航',
    stop: '停止导航',
    choices: '请选择目的地',
    nearby: '导航到附近地点',
    overview: '全程路线',
    liveMap: '街道小地图',
    disconnected: '连接断开。恢复连接后继续。',
    locating: '正在获取当前位置',
    routing: '正在规划路线',
    active: '导航中',
    waiting: '等待有效定位',
    rerouting: '正在重算路线',
    arrived: '已到达',
    stopped: '导航已停止',
    error: '无法继续导航',
    remaining: (distance: string, mins: number) => `剩余 ${distance} · 约 ${mins} 分钟`,
    turn: (distance: string) => `下个转弯 ${distance}`,
  },
  en: {
    title: 'Navigation',
    destination: 'Enter a destination',
    walk: 'Walk',
    bicycle: 'Cycle',
    start: 'Start navigation',
    stop: 'Stop navigation',
    choices: 'Choose a destination',
    nearby: 'Navigate to a nearby place',
    overview: 'Full route',
    liveMap: 'Street mini-map',
    disconnected: 'Disconnected. The route can resume once you reconnect.',
    locating: 'Finding your location',
    routing: 'Planning the route',
    active: 'Navigating',
    waiting: 'Waiting for an accurate location',
    rerouting: 'Recalculating the route',
    arrived: 'Arrived',
    stopped: 'Navigation stopped',
    error: 'Could not continue navigation',
    remaining: (distance: string, mins: number) => `${distance} remaining · about ${mins} min`,
    turn: (distance: string) => `Next turn in ${distance}`,
  },
}[lang];

function distance(meters: number): string {
  return meters >= 1000 ? `${(meters / 1000).toFixed(1)} km` : `${Math.round(meters)} m`;
}

export class NavigationPanel {
  private readonly destination: HTMLInputElement;
  private readonly mode: HTMLSelectElement;
  private readonly start: HTMLButtonElement;
  private readonly stop: HTMLButtonElement;
  private readonly position: HTMLElement;
  private readonly action: HTMLElement;
  private readonly detail: HTMLElement;
  private readonly choices: HTMLElement;
  private readonly nearby: HTMLSelectElement;
  private readonly warning: HTMLElement;
  private readonly map: NavigationMapRenderer;
  private available = false;
  private navigating = false;

  constructor(
    private readonly root: HTMLElement,
    private readonly send: (request: NavigationRequest) => boolean,
    hudImage: (image: string | null) => void,
  ) {
    // All copy in the template is static and localized. Provider strings use textContent.
    root.innerHTML = `
      <h2>${messages.title}</h2>
      <form data-nav-form>
        <input data-nav-destination type="search" maxlength="200" autocomplete="off"
               placeholder="${messages.destination}" aria-label="${messages.destination}" required>
        <select data-nav-mode aria-label="${messages.title}">
          <option value="walk">${messages.walk}</option>
          <option value="bicycle">${messages.bicycle}</option>
        </select>
        <button data-nav-start type="submit">${messages.start}</button>
      </form>
      <select data-nav-nearby aria-label="${messages.nearby}" hidden></select>
      <div data-nav-choices hidden></div>
      <p data-nav-position role="status"></p>
      <strong data-nav-action hidden></strong>
      <p data-nav-detail hidden></p>
      <p data-nav-warning hidden></p>
      <div data-nav-maps></div>
      <button data-nav-stop type="button" hidden>${messages.stop}</button>
    `;
    this.destination = root.querySelector<HTMLInputElement>('[data-nav-destination]')!;
    this.mode = root.querySelector<HTMLSelectElement>('[data-nav-mode]')!;
    this.start = root.querySelector<HTMLButtonElement>('[data-nav-start]')!;
    this.stop = root.querySelector<HTMLButtonElement>('[data-nav-stop]')!;
    this.position = root.querySelector<HTMLElement>('[data-nav-position]')!;
    this.action = root.querySelector<HTMLElement>('[data-nav-action]')!;
    this.detail = root.querySelector<HTMLElement>('[data-nav-detail]')!;
    this.choices = root.querySelector<HTMLElement>('[data-nav-choices]')!;
    this.nearby = root.querySelector<HTMLSelectElement>('[data-nav-nearby]')!;
    this.warning = root.querySelector<HTMLElement>('[data-nav-warning]')!;
    this.map = new NavigationMapRenderer(hudImage);
    this.map.live.hidden = true;
    this.map.overview.hidden = true;
    this.map.live.setAttribute('aria-label', messages.liveMap);
    this.map.overview.setAttribute('aria-label', messages.overview);
    const mapGroup = root.querySelector('[data-nav-maps]')!;
    mapGroup.append(this.map.live, this.map.overview);
    root.querySelector('[data-nav-form]')!.addEventListener('submit', event => {
      event.preventDefault();
      const destination = this.destination.value.trim();
      if (!destination) return;
      if (!this.send({ action: 'start', destination, mode: this.mode.value as NavigationMode })) {
        this.position.textContent = messages.disconnected;
      }
    });
    this.stop.addEventListener('click', () => {
      if (!this.send({ action: 'stop' })) this.position.textContent = messages.disconnected;
    });
    this.nearby.addEventListener('change', () => {
      const choice = Number(this.nearby.value);
      this.nearby.value = '';
      if (choice && !this.send({ action: 'start', choice, mode: this.mode.value as NavigationMode })) {
        this.position.textContent = messages.disconnected;
      }
    });
    this.controls();
  }

  setAvailable(available: boolean): void {
    this.available = available;
    if (!available) {
      this.choices.hidden = true;
      this.showNearby([]);
      this.map.clear();
      this.action.hidden = true;
      this.detail.hidden = true;
      this.warning.hidden = true;
      if (this.navigating) this.position.textContent = messages.disconnected;
    }
    this.controls();
  }

  update(state: NavigationState): void {
    this.navigating = !['arrived', 'error', 'stopped'].includes(state.status);
    this.position.textContent = [messages[state.status] ?? messages.error, state.label].filter(Boolean).join(' · ');
    this.choices.hidden = true;
    const guidanceReady = this.navigating && state.status === 'active';
    this.action.textContent = guidanceReady ? state.instruction ?? '' : '';
    this.action.hidden = !this.action.textContent;
    const progress: string[] = [];
    if (guidanceReady && Number.isFinite(state.distance_m)) progress.push(messages.turn(distance(state.distance_m!)));
    if (guidanceReady && Number.isFinite(state.remaining_m) && Number.isFinite(state.remaining_s)) {
      progress.push(messages.remaining(distance(state.remaining_m!), Math.ceil(state.remaining_s! / 60)));
    }
    this.detail.textContent = progress.join(' · ');
    this.detail.hidden = !progress.length;
    this.warning.textContent = this.navigating && Array.isArray(state.warnings) ? state.warnings.join(' ') : '';
    this.warning.hidden = !this.warning.textContent;
    this.map.update(state);
    this.controls();
  }

  showChoices(message: NavigationChoices): void {
    this.showNearby([]);
    this.choices.replaceChildren();
    if (!Array.isArray(message.items) || !message.items.length) {
      this.choices.hidden = true;
      return;
    }
    const heading = document.createElement('strong');
    heading.textContent = messages.choices;
    this.choices.append(heading);
    message.items.forEach((item, index) => {
      const button = document.createElement('button');
      button.type = 'button';
      button.textContent = [item.label, item.address].filter(Boolean).join(' · ');
      button.addEventListener('click', () => {
        if (this.send({ action: 'start', choice: index + 1, mode: message.mode })) {
          this.choices.hidden = true;
        } else this.position.textContent = messages.disconnected;
      });
      this.choices.append(button);
    });
    this.choices.hidden = false;
  }

  showNearby(items: NearbyPlace[]): void {
    this.nearby.replaceChildren(new Option(messages.nearby, ''));
    items.slice(0, 5).forEach((item, index) => {
      const label = [item.name, item.address].filter(Boolean).join(' · ');
      this.nearby.add(new Option(label, String(index + 1)));
    });
    this.nearby.hidden = items.length === 0;
  }

  showMap(message: NavigationMap): void {
    void this.map.setViewport(message);
  }

  private controls(): void {
    this.root.hidden = !this.available && !this.navigating;
    this.start.disabled = !this.available;
    this.stop.disabled = !this.available;
    this.stop.hidden = !this.navigating;
  }
}
