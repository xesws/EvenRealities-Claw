/**
 * 手机端页面（移动优先，深色 + 绿色点缀）。
 * 两个屏：配对屏（网关地址 + 6 位配对码）/ 主屏（按住说话、状态行、眼镜画面预览、
 * ●REC、打断/清屏、设置、眼镜连接状态+电量）。
 */
import { lang, t } from './strings';
import { CANVAS, LAYOUT, LINE_HEIGHT } from './hud';
import type { NearbyPlace, NavigationChoices, NavigationMap, NavigationRequest, NavigationState } from './types';
import { JobPanel } from './jobs';
import type { JobRequest } from './types';
import { SessionPanel } from './sessions';
import { NavigationPanel } from './navigation-panel';
import './style.css';
import type { FrameContainers, FrameMessage, SessionAction, SessionPage } from './types';

export interface UiCallbacks {
  onPairSubmit: (url: string, code: string) => void;
  onPttStart: () => void;
  onPttStop: () => void;
  onPttCancel: () => void;
  onAbort: () => void;
  onReset: () => void;
  onJob?: JobRequest;
  onSessions?: (action: SessionAction, id?: string, offset?: number) => Promise<SessionPage>;
  onSettingsSave: (url: string) => void;
  onRepair: () => void;
  onNavigationRequest?: (request: NavigationRequest) => boolean;
  onNavigationImage?: (image: string | null) => void;
}

/** 从当前页面 origin 自动推导默认网关地址 ws(s)://host/ws。 */
export function defaultGatewayUrl(): string {
  const proto = location.protocol === 'https:' ? 'wss://' : 'ws://';
  return `${proto}${location.host}/ws`;
}

export class LensUi {
  private root!: HTMLElement;
  private els!: {
    connPill: HTMLElement;
    notice: HTMLElement;
    screenPair: HTMLElement;
    screenMain: HTMLElement;
    pairUrl: HTMLInputElement;
    pairCode: HTMLInputElement;
    pairBtn: HTMLButtonElement;
    pairError: HTMLElement;
    recDot: HTMLElement;
    statusText: HTMLElement;
    previewWrap: HTMLElement;
    preview: HTMLElement;
    pvStatus: HTMLElement;
    pvBody: HTMLElement;
    pvFoot: HTMLElement;
    pvNavMap: HTMLImageElement;
    glassesRow: HTMLElement;
    pttBtn: HTMLButtonElement;
    abortBtn: HTMLButtonElement;
    resetBtn: HTMLButtonElement;
    settingsBtn: HTMLButtonElement;
    settings: HTMLElement;
    settingsUrl: HTMLInputElement;
    settingsSave: HTMLButtonElement;
    repairBtn: HTMLButtonElement;
  };
  private pttPressed = false;
  private toastTimer: number | null = null;
  private places?: HTMLElement;
  private jobs?: JobPanel;
  private sessions: SessionPanel | null = null;
  private navigation?: NavigationPanel;
  private navImage: string | null = null;
  private navFrame = false;

  constructor(private readonly cb: UiCallbacks) {}

  mount(container?: HTMLElement): void {
    const host = container ?? document.getElementById('app') ?? document.body;
    const root = document.createElement('div');
    root.className = 'lens-app';
    root.innerHTML = `
      <header class="topbar">
        <div class="brand">Open<span class="claw">Claw</span> Lens</div>
        <div class="conn-pill" data-el="connPill">${t.connIdle}</div>
      </header>
      <div class="notice" data-el="notice" hidden></div>

      <section class="screen" data-el="screenPair" hidden>
        <h1>${t.pairTitle}</h1>
        <label class="field">${t.fieldGateway}
          <input data-el="pairUrl" type="text" autocapitalize="off" autocomplete="off"
                 spellcheck="false" placeholder="wss://example.com/ws">
        </label>
        <label class="field">${t.fieldPairCode}
          <input data-el="pairCode" class="code" type="text" inputmode="numeric"
                 maxlength="6" placeholder="······">
        </label>
        <button class="primary" data-el="pairBtn">${t.pairBtn}</button>
        <p class="error" data-el="pairError" hidden></p>
        <p class="hint">${t.pairHint}</p>
      </section>

      <section class="screen" data-el="screenMain" hidden>
        <div class="statusline">
          <span class="rec" data-el="recDot" hidden>●REC</span>
          <span data-el="statusText">${t.statusIdle}</span>
        </div>
        <div class="preview-wrap" data-el="previewWrap">
          <div class="preview" data-el="preview">
            <div class="pv pv-status" data-el="pvStatus"></div>
            <div class="pv pv-body" data-el="pvBody"></div>
            <div class="pv pv-foot" data-el="pvFoot"></div>
            <img class="pv-nav-map" data-el="pvNavMap" alt="" hidden>
          </div>
        </div>
        <div class="glasses-row" data-el="glassesRow">${t.glassesUnknown}</div>
        <button class="ptt" data-el="pttBtn">${t.ptt}</button>
        <section class="navigation-panel" data-el="navigationPanel" hidden></section>
        <section class="session-panel" data-el="sessionPanel" aria-label="${t.currentSession}" hidden></section>
        <section data-el="placesPanel" hidden></section>
        <section class="session-panel" data-el="jobPanel" hidden></section>
        <div class="btnrow">
          <button data-el="abortBtn">${t.abort}</button>
          <button data-el="resetBtn">${t.reset}</button>
          <button data-el="settingsBtn">${t.settings}</button>
        </div>
        <section class="settings" data-el="settings" hidden>
          <label class="field">${t.fieldGateway}
            <input data-el="settingsUrl" type="text" autocapitalize="off"
                   autocomplete="off" spellcheck="false">
          </label>
          <button data-el="settingsSave">${t.save}</button>
          <button class="danger" data-el="repairBtn">${t.repair}</button>
        </section>
      </section>
    `;
    host.appendChild(root);
    this.root = root;

    const pick = <T extends HTMLElement>(name: string): T => {
      const el = root.querySelector<T>(`[data-el="${name}"]`);
      if (!el) throw new Error(`UI 元素缺失: ${name}`);
      return el;
    };
    this.els = {
      connPill: pick('connPill'),
      notice: pick('notice'),
      screenPair: pick('screenPair'),
      screenMain: pick('screenMain'),
      pairUrl: pick('pairUrl'),
      pairCode: pick('pairCode'),
      pairBtn: pick('pairBtn'),
      pairError: pick('pairError'),
      recDot: pick('recDot'),
      statusText: pick('statusText'),
      previewWrap: pick('previewWrap'),
      preview: pick('preview'),
      pvStatus: pick('pvStatus'),
      pvBody: pick('pvBody'),
      pvFoot: pick('pvFoot'),
      pvNavMap: pick('pvNavMap'),
      glassesRow: pick('glassesRow'),
      pttBtn: pick('pttBtn'),
      abortBtn: pick('abortBtn'),
      resetBtn: pick('resetBtn'),
      settingsBtn: pick('settingsBtn'),
      settings: pick('settings'),
      settingsUrl: pick('settingsUrl'),
      settingsSave: pick('settingsSave'),
      repairBtn: pick('repairBtn'),
    };
    this.places = pick('placesPanel');
    if (this.cb.onNavigationRequest) this.navigation = new NavigationPanel(
      pick('navigationPanel'), this.cb.onNavigationRequest, (image) => {
        this.navImage = image;
        this.updateNavPreview();
        this.cb.onNavigationImage?.(image);
      },
    );
    if (this.cb.onJob) this.jobs = new JobPanel(pick('jobPanel'), this.cb.onJob);
    if (this.cb.onSessions) {
      this.sessions = new SessionPanel(pick('sessionPanel'), this.cb.onSessions, () => this.setSessionControls(false));
    }

    this.applyHudGeometry();
    this.bindEvents();
    this.fitPreview();
    window.addEventListener('resize', () => this.fitPreview());
  }

  showPlaces(items: NearbyPlace[], gatewayUrl: string): void {
    this.navigation?.showNearby(items);
    if (!this.places) return;
    this.places.replaceChildren();
    this.places.hidden = !items.length;
    if (!items.length) return;
    const url = new URL('/maps/nearby', gatewayUrl);
    url.protocol = url.protocol === 'wss:' ? 'https:' : 'http:';
    url.searchParams.set('lang', lang);
    const frame = document.createElement('iframe');
    frame.title = t.nearbyPlaces;
    frame.className = 'places-map';
    frame.onload = () => frame.contentWindow?.postMessage({ type: 'lens.places', items }, url.origin);
    frame.src = url.href;
    this.places.append(frame);
  }

  updateJobs(available: boolean): void {
    this.jobs?.update(available);
  }

  setNavigationAvailable(available: boolean): void {
    this.navigation?.setAvailable(available);
  }

  showNavigation(state: NavigationState): void {
    this.navigation?.update(state);
  }

  showNavigationMap(map: NavigationMap): void {
    this.navigation?.showMap(map);
  }

  showNavigationChoices(choices: NavigationChoices): void {
    this.navigation?.showChoices(choices);
  }

  private updateNavPreview(): void {
    const image = this.els.pvNavMap;
    image.hidden = !this.navFrame || !this.navImage;
    if (!image.hidden && this.navImage) image.src = this.navImage;
    else image.removeAttribute('src');
  }

  setSessionControls(available: boolean): void {
    this.sessions?.setAvailable(available);
    this.els.resetBtn.hidden = available;
  }

  refreshSessions(onlyIfEmpty = false): void {
    this.sessions?.refresh(onlyIfEmpty);
  }

  private bindEvents(): void {
    const e = this.els;

    e.pairBtn.addEventListener('click', () => {
      const url = e.pairUrl.value.trim();
      const code = e.pairCode.value.trim();
      if (!/^wss?:\/\//.test(url)) {
        this.showPairError(t.pairBadUrl);
        return;
      }
      if (!/^\d{6}$/.test(code)) {
        this.showPairError(t.pairBadCode);
        return;
      }
      this.showPairError('');
      this.cb.onPairSubmit(url, code);
    });

    // 按住说话：pointerdown 开始；pointerup 结束；cancel/离开 取消
    const ptt = e.pttBtn;
    ptt.addEventListener('pointerdown', (ev) => {
      ev.preventDefault();
      if (this.pttPressed) return;
      this.pttPressed = true;
      try {
        ptt.setPointerCapture(ev.pointerId);
      } catch {
        // 某些 WebView 不支持，忽略
      }
      ptt.classList.add('active');
      ptt.textContent = t.pttActive;
      this.cb.onPttStart();
    });
    ptt.addEventListener('pointerup', () => {
      if (!this.pttPressed) return;
      this.endPtt();
      this.cb.onPttStop();
    });
    const cancel = () => {
      if (!this.pttPressed) return;
      this.endPtt();
      this.cb.onPttCancel();
    };
    ptt.addEventListener('pointercancel', cancel);
    ptt.addEventListener('pointerleave', cancel);

    e.abortBtn.addEventListener('click', () => this.cb.onAbort());
    e.resetBtn.addEventListener('click', () => this.cb.onReset());
    e.settingsBtn.addEventListener('click', () => {
      e.settings.hidden = !e.settings.hidden;
    });
    e.settingsSave.addEventListener('click', () => {
      const url = e.settingsUrl.value.trim();
      if (!/^wss?:\/\//.test(url)) {
        this.toast(t.pairBadUrl);
        return;
      }
      this.cb.onSettingsSave(url);
    });
    e.repairBtn.addEventListener('click', () => this.cb.onRepair());
  }

  /**
   * 同步"按住说话"按钮的外观（**只改 UI，不触发任何回调**）。
   * 供外部取消路径复用：手势退出、前台交互层关闭、开麦失败、镜腿长按。
   *
   * `pttPressed` 的处理是**刻意不对称**的：
   * - 置 false 会清掉它 —— 外部取消之后，手指真正抬起时 `pointerup` 才会空转，
   *   不重复发一次 ptt stop。这是这个标志原本的用途。
   * - 置 true **不**设它。这个标志的语义是「此刻有指针正按在这个按钮上」，
   *   只有 `pointerdown` 有资格声称这件事。镜腿长按发起的录音只该改外观 ——
   *   一旦置真，下面 `pointerleave` / `pointerup` 的守卫就失效了，于是光标从按钮
   *   边缘掠过就能杀掉一次录音。而按钮文字这时刚从"按住说话"变成更长的"松开发送"，
   *   边界会自己移到静止的光标下面，浏览器合成一个 pointerleave —— 真链路上就是这么
   *   触发的：mic open 之后约一秒 mic closed，全程没有任何 release 事件。
   *
   * 防双开不依赖这个标志：`PttController.start()` 自己有 `if (this.pttActive) return`。
   * "按一下手机按钮结束一次镜腿起的录音"也照常有效：pointerdown 会正常置真。
   */
  setPttActive(active: boolean): void {
    if (!active) this.pttPressed = false;
    const ptt = this.els.pttBtn;
    ptt.classList.toggle('active', active);
    ptt.textContent = active ? t.pttActive : t.ptt;
  }

  private endPtt(): void {
    this.setPttActive(false);
  }

  /**
   * 把手机预览的三个区**按 HUD 契约**摆好，而不是在 CSS 里写死一套。
   * 契约（`protocol/hud-contract.json`）同时被网关的排版引擎和插件的建页逻辑读取，
   * 于是"预览里看到的版式"与"眼镜上真实的版式"不可能漂移。
   * 亮度用 opacity 近似 `textColor` 0~4 —— 那是 G2 上唯一真实存在的视觉分层手段。
   */
  private applyHudGeometry(): void {
    this.els.preview.style.width = `${CANVAS.width}px`;
    this.els.preview.style.height = `${CANVAS.height}px`;
    const slot: Record<string, HTMLElement> = {
      status: this.els.pvStatus,
      body: this.els.pvBody,
      foot: this.els.pvFoot,
    };
    for (const c of LAYOUT) {
      const el = slot[c.name];
      if (!el) continue;
      el.style.top = `${c.y}px`;
      el.style.left = `${c.x}px`;
      el.style.width = `${c.w}px`;
      el.style.height = `${c.h}px`;
      el.style.lineHeight = `${LINE_HEIGHT}px`;
      el.style.opacity = String(0.35 + 0.1625 * (c.textColor ?? 4));
    }
  }

  private fitPreview(): void {
    const w = this.els.previewWrap.clientWidth;
    if (w <= 0) return;
    const scale = Math.min(1, w / CANVAS.width);
    this.els.preview.style.transform = `scale(${scale})`;
    this.els.previewWrap.style.height = `${Math.round(CANVAS.height * scale)}px`;
  }

  // ---------- 屏切换 ----------

  showPairScreen(prefillUrl: string): void {
    this.els.screenMain.hidden = true;
    this.els.screenPair.hidden = false;
    if (!this.els.pairUrl.value) this.els.pairUrl.value = prefillUrl;
    requestAnimationFrame(() => this.fitPreview());
  }

  showMainScreen(gatewayUrl: string, simulator = false): void {
    this.els.screenPair.hidden = true;
    this.els.screenMain.hidden = false;
    this.els.settingsUrl.value = gatewayUrl;
    this.els.settingsBtn.hidden = simulator;
    requestAnimationFrame(() => this.fitPreview());
  }

  // ---------- 状态展示 ----------

  setConn(text: string, kind: 'online' | 'bad' | 'plain' = 'plain'): void {
    this.els.connPill.textContent = text;
    this.els.connPill.classList.toggle('online', kind === 'online');
    this.els.connPill.classList.toggle('bad', kind === 'bad');
  }

  setBridgeNotice(text: string): void {
    this.els.notice.textContent = text;
    this.els.notice.hidden = !text;
  }

  showPairError(message: string): void {
    this.els.pairError.textContent = message;
    this.els.pairError.hidden = !message;
  }

  /** 镜像渲染帧：状态行 + 眼镜画面预览 + ●REC。 */
  setFrame(frame: FrameMessage): void {
    this.navFrame = frame.state === 'NAV';
    this.els.pvBody.style.width = this.navFrame ? '304px' : '';
    if (!this.navFrame) this.els.pvBody.style.width = `${LAYOUT.find(c => c.name === 'body')?.w ?? CANVAS.width}px`;
    this.updateNavPreview();
    this.setPreview(frame.containers);
    this.els.statusText.textContent = frame.containers.status || t.statusIdle;
    this.els.recDot.hidden = !frame.meta?.rec;
  }

  setPreview(containers: Partial<FrameContainers>): void {
    if (containers.status !== undefined) this.els.pvStatus.textContent = containers.status;
    if (containers.body !== undefined) this.els.pvBody.textContent = containers.body;
    if (containers.foot !== undefined) this.els.pvFoot.textContent = containers.foot;
  }

  /** 本地看门狗时同步盖掉手机侧状态。 */
  setStatusLine(text: string): void {
    this.els.statusText.textContent = text;
    this.els.recDot.hidden = true;
  }

  setGlassesStatus(text: string): void {
    this.els.glassesRow.textContent = text;
  }

  toast(message: string): void {
    let el = this.root.querySelector<HTMLElement>('.toast');
    if (!el) {
      el = document.createElement('div');
      el.className = 'toast';
      this.root.appendChild(el);
    }
    const toastEl = el;
    toastEl.textContent = message;
    toastEl.hidden = false;
    if (this.toastTimer !== null) window.clearTimeout(this.toastTimer);
    this.toastTimer = window.setTimeout(() => {
      toastEl.hidden = true;
      this.toastTimer = null;
    }, 3000);
  }
}
