/**
 * 宿主 mock —— **自动化夹具，不是保真基准**。
 *
 * 保真基准是官方 `@evenrealities/evenhub-simulator`（真字体、4-bit 灰阶、真固件折行）。
 * 本文件的职责是官方模拟器做不到的那一半：**可编程、可注入故障、可在 CI 里跑**。
 * 每条结论属于哪一档见 docs/SIMULATOR-PARITY.md。
 *
 * 桥接协议：SDK 通过 window.flutter_inappwebview.callHandler('evenAppMessage', <JSON 字符串>)
 * 调宿主（信封 {type:'call_even_app_method', method, data}，handler 返回值即 Promise 结果）；
 * 宿主通过 window._listenEvenAppMessage({type:'listen_even_app_data', method, data}) 推事件。
 * 以上信封形状均已用 SDK 0.0.14 实测确认（见 docs/HARDWARE-SPEC.md §桥接实测）。
 *
 * 本轮相对旧版的五处保真修复（旧版对真机风险的检出率为 0）：
 *
 * 1. **删掉两档字号**。旧版按容器高度在 24px/32px 之间切换、行高写死 44px —— G2 **根本没有
 *    字号控制**，行高恒为 27px。字号分层是虚构的，会让人在模拟器里看到真机上不存在的层次。
 * 2. **字库外字符静默丢弃**。判据来自官方 `@evenrealities/pretext`：`getAdvW(cp) === 0`
 *    即该码点不在 G2 字库，固件会跳过且**不画豆腐块**。旧版用桌面浏览器字体，什么都画得出来。
 * 3. **折行用 pretext 的真实字形度量**，并逐行与 `measureTextWrap` 的行数交叉校验；
 *    超出 `floor(h/27)` 行的内容按固件行为裁掉并告警（旧版靠 CSS `word-break` 瞎折）。
 * 4. **`createStartUpPageContainer` 一个页面生命周期只能调一次**，第二次返回 invalid(1)。
 *    旧版恒返回 0 且可无限重复 —— harness 跑得通、真机上第二次直接失败。
 * 5. **补齐 SDK 自己不校验的那些约束**（实测：`validateEvenHubPageContainer` 只管
 *    zOrder / textColor / menu，**不管**内容长度、isEventCapture 数量、containerName 长度、
 *    几何越界），并补 `getDeviceInfo` / 前台进出事件 / 5 手势 × 4 来源 / 故障注入。
 */
import { getAdvW, getTextWidth, measureTextWrap } from '@evenrealities/pretext';
import { CANVAS, LINE_HEIGHT } from '../src/hud';
import type { NavigationFix } from '../src/types';
import { isG2Png } from '../src/g2-image';

// ---------------------------------------------------------------- 常量与出处

/**
 * 单容器内容长度上限 = **UTF-8 999 字节**（不是 1000 字符）。
 *
 * SDK README 写「≤1000 字符」，模拟器 v0.7.1 更新日志写「bytes limit 999」，差三倍。
 * 用 `tools/g2probe.mjs` 在官方模拟器上实测拍板（见 docs/HARDWARE-SPEC.md §2.1）：
 *   '中'×333 = 999 字节 → true ✅ ／ '中'×334 = 1002 字节 → false ❌
 *   'a'×1000 = 1000 **字符**、1000 字节 → false ❌  ← 决定性的一行：字符口径没超，仍然失败
 */
const CONTENT_BYTES_LIMIT = 999;
/** `containerName` ≤ 16 字符（官方文档站 /docs/build/containers）。 */
const NAME_MAX = 16;
/** 每页容器总数 1~12，其中文本容器 ≤ 8。 */
const TOTAL_MAX = 12;
const TEXT_MAX = 8;

/** `StartUpPageCreateResult`：0 成功 / 1 invalid / 2 oversize / 3 outOfMemory。 */
export type CreateResult = 0 | 1 | 2 | 3;

/** `OsEventTypeList`（SDK 0.0.14）。CLICK=0 是 protobuf 零值，上线时会被省略。 */
const EVT = {
  CLICK: 0,
  SCROLL_TOP: 1,
  SCROLL_BOTTOM: 2,
  DOUBLE_CLICK: 3,
  FOREGROUND_ENTER: 4,
  FOREGROUND_EXIT: 5,
  ABNORMAL_EXIT: 6,
  SYSTEM_EXIT: 7,
  LONG_PRESS: 9,
  LONG_PRESS_RELEASE: 10,
} as const;

/** `EventSourceType`：0 DUMMY_NULL / 1 GLASSES_R / 2 RING / 3 GLASSES_L。 */
const SRC = { unknown: 0, glassesR: 1, ring: 2, glassesL: 3 } as const;

export type GestureKind =
  | 'tap'
  | 'doubleTap'
  | 'swipeUp'
  | 'swipeDown'
  | 'longPress'
  | 'longPressRelease';
export type GestureSource = keyof typeof SRC;

const GESTURE_EVENT: Record<GestureKind, number> = {
  tap: EVT.CLICK,
  doubleTap: EVT.DOUBLE_CLICK,
  swipeUp: EVT.SCROLL_TOP,
  swipeDown: EVT.SCROLL_BOTTOM,
  longPress: EVT.LONG_PRESS,
  longPressRelease: EVT.LONG_PRESS_RELEASE,
};

// ---------------------------------------------------------------- 类型

interface CallEnvelope {
  type: string;
  method: string;
  data?: Record<string, unknown>;
}

interface TextContainerDef {
  containerID?: number;
  containerName?: string;
  xPosition?: number;
  yPosition?: number;
  width?: number;
  height?: number;
  borderWidth?: number;
  paddingLength?: number;
  content?: string;
  isEventCapture?: number;
  textColor?: number;
}

type ImageContainerDef = Pick<TextContainerDef, 'containerID' | 'containerName' | 'xPosition' | 'yPosition' | 'width' | 'height'>;

/** 可注入的故障。`null` = 按真实校验结果，不注入。 */
export interface MockFaults {
  /** 强制 createStartUpPageContainer 的返回码 */
  createResult: CreateResult | null;
  /** 强制 rebuildPageContainer 的返回值 */
  rebuildOk: boolean | null;
  /** 强制 textContainerUpgrade 的返回值（测"写失败不能毒化去重缓存"） */
  upgradeOk: boolean | null;
  /** 麦克风被系统/其它 App 抢占 → audioControl(true) 返回 false */
  micDenied: boolean;
  /** 每次 bridge 调用的模拟 BLE 往返延迟 */
  bridgeDelayMs: number;
  /** bridge 调用永不 settle（测 B1 的 5s 超时保护） */
  bridgeHang: boolean;
}

export interface MockStats {
  createCalls: number;
  rebuildCalls: number;
  upgradeCalls: number;
  upgradeFailures: number;
  droppedGlyphs: number;
  overflowLines: number;
}

export interface EvenHostMock {
  setLocationSource(source: 'browser' | 'replay'): void;
  pushLocation(point: Omit<NavigationFix, 'timestamp'>): void;
  /** 5 种手势 × 4 种来源。tap/unknown 会**故意省略** protobuf 零值字段。 */
  simulateGesture(kind: GestureKind, source?: GestureSource): void;
  /** 前台交互层关闭（页面仍挂载）——插件绝不能借此断开 WS */
  simulateForegroundExit(): void;
  /** 重新回到前台 */
  simulateForegroundEnter(): void;
  /** 系统退出 / 异常退出（真正的 teardown） */
  simulateExit(abnormal?: boolean): void;
  /** 断网模拟：关掉页面里所有活动 WebSocket */
  killSockets(): number;
  /** 推送**眼镜**的设备状态（电量/佩戴等） */
  pushDeviceStatus(partial?: Record<string, unknown>): void;
  /**
   * 推送 **R1 戒指**的设备状态。
   *
   * 这是遥测通路上最容易出错的一条：`DeviceStatus` 里只有 sn、没有 model
   * （SDK `dist/index.d.ts:143`），戒指与眼镜走的是同一套推送。夹具必须能造出
   * 这个场景，否则"按型号过滤"永远只是注释里的一句承诺。
   */
  pushRingStatus(partial?: Record<string, unknown>): void;
  /** 读回眼镜屏上**实际渲染**的文本（已丢弃字库外字符、已按固件折行、已裁掉溢出行） */
  screenText(): Record<string, string[]>;
  readonly micOpen: boolean;
  readonly faults: MockFaults;
  readonly stats: MockStats;
}

export interface MockOptions {
  /** 576×288 的"眼镜屏"宿主元素 */
  screen: HTMLElement;
  onLog?: (line: string) => void;
  onMicState?: (open: boolean) => void;
}

const STORAGE_PREFIX = 'evenmock.';
const TARGET_RATE = 16000;
/** ~100ms @ 16kHz = 1600 样本 */
const CHUNK_SAMPLES = 1600;

// ---------------------------------------------------------------- 字形与折行

const utf8 = new TextEncoder();

/**
 * 屏上字体。**渲染和测量必须用同一个值**，所以抽成常量：以前 `buildScreen` 内联了
 * 一份字体串，谁改了那一份、测量那头不会跟着改，字形就会重新开始互相压。
 *
 * 必须是**比例字体**。这里原来写的是 SF Mono —— 实测拿它画拉丁文，整行比 pretext
 * 算出的 G2 宽度宽 **46.6%**。实测同一句话的宽度（目标 = pretext 的 G2 度量）：
 *   SF Mono 20px    英 +46.6%   中 +8.0%
 *   本 stack 20px   英  +3.3%   中 +2.0%
 *
 * G2 **没有字号控制**，全屏单一字号；字号按 CJK advance(20px) 取。
 */
const FONT_SIZE = 20;
const FONT_STACK =
  "'Helvetica Neue', Helvetica, 'PingFang SC', 'Noto Sans CJK SC', sans-serif";

/**
 * 浏览器里这个字形实际有多宽（px）。
 *
 * 存在的理由：G2 的 advance 和浏览器字体的字形宽度**逐字都不一样**。整行总宽只差
 * 3.3%，但那是平均值 —— `W` 在浏览器里明显宽于它的 G2 advance，`i`/`l` 明显窄。
 * 早先的画法是把字形塞进 advance 宽的盒子里居中，于是宽的溢出盒子跟邻居**重叠**
 * （`What's` 的 `Wh` 粘成一团），窄的两侧留白，字距忽宽忽窄。
 * 拿到实测宽度才能把每个字形横向缩放到自己的 advance 盒里。
 */
const browserGlyphW = new Map<string, number>();
let measureCtx: CanvasRenderingContext2D | null = null;

function browserWidth(ch: string): number {
  const hit = browserGlyphW.get(ch);
  if (hit !== undefined) return hit;
  if (!measureCtx) {
    measureCtx = document.createElement('canvas').getContext('2d');
    if (measureCtx) measureCtx.font = `${FONT_SIZE}px ${FONT_STACK}`;
  }
  const w = measureCtx ? measureCtx.measureText(ch).width : 0;
  browserGlyphW.set(ch, w);
  return w;
}

/** 该码点是否在 G2 字库内。判据：pretext 的 advance 为 0 ⇒ 回退链上没有任何字体覆盖它。 */
function inFont(cp: number): boolean {
  return getAdvW(cp) > 0;
}

/**
 * 固件的缺字行为：**静默跳过，不留占位框**。
 * 返回过滤后的字符串与被丢弃的字符列表（`\n` 永远保留，官方明确它是换行符）。
 */
function dropMissingGlyphs(text: string): { kept: string; dropped: string[] } {
  const dropped: string[] = [];
  let kept = '';
  for (const ch of text) {
    const cp = ch.codePointAt(0) ?? 0;
    if (ch === '\n' || inFont(cp)) kept += ch;
    else dropped.push(`${ch}(U+${cp.toString(16).toUpperCase().padStart(4, '0')})`);
  }
  return { kept, dropped };
}

/** 断行机会：空格、连字符之后可断；CJK 每字之间都可断。 */
function isCjk(cp: number): boolean {
  return (
    (cp >= 0x1100 && cp <= 0x11ff) ||
    (cp >= 0x2e80 && cp <= 0xa4cf) ||
    (cp >= 0xac00 && cp <= 0xd7a3) ||
    (cp >= 0xf900 && cp <= 0xfaff) ||
    (cp >= 0xfe30 && cp <= 0xfe4f) ||
    (cp >= 0xff00 && cp <= 0xff60) ||
    (cp >= 0xffe0 && cp <= 0xffe6) ||
    (cp >= 0x20000 && cp <= 0x3ffff)
  );
}

/** 把一段无换行文本切成最小不可分单元（一个 CJK 字 / 一个拉丁词含尾随空格或连字符）。 */
function tokenize(text: string): string[] {
  const out: string[] = [];
  let buf = '';
  for (const ch of text) {
    const cp = ch.codePointAt(0) ?? 0;
    if (isCjk(cp)) {
      if (buf) {
        out.push(buf);
        buf = '';
      }
      out.push(ch);
    } else if (ch === ' ' || ch === '-') {
      out.push(buf + ch);
      buf = '';
    } else {
      buf += ch;
    }
  }
  if (buf) out.push(buf);
  return out;
}

/**
 * 复刻固件折行（*"Text wraps at the container width."*）。
 * 宽度全部走 pretext —— 与固件 LVGL 同一套 advance + kerning + 逐字形取整。
 * `\n` 是硬换行（官方：*"'\n' is a line break."*）。
 */
function wrapForFirmware(text: string, maxWidth: number): string[] {
  if (maxWidth <= 0) return text.split('\n');
  const lines: string[] = [];
  for (const para of text.split('\n')) {
    let line = '';
    for (const unit of tokenize(para)) {
      if (line !== '' && getTextWidth(line + unit) > maxWidth) {
        lines.push(line);
        line = unit.startsWith(' ') ? unit.slice(1) : unit;
        // 单个 token 本身就超宽（超长拉丁词）：按字符硬切
        while (getTextWidth(line) > maxWidth && [...line].length > 1) {
          const chars = [...line];
          let cut = chars.length - 1;
          while (cut > 1 && getTextWidth(chars.slice(0, cut).join('')) > maxWidth) cut--;
          lines.push(chars.slice(0, cut).join(''));
          line = chars.slice(cut).join('');
        }
      } else {
        line += unit;
      }
    }
    lines.push(line);
  }
  return lines;
}

// ---------------------------------------------------------------- 主体

export function installEvenHostMock(opts: MockOptions): EvenHostMock {
  const log = (line: string) => opts.onLog?.(line);
  const containers = new Map<number, { el: HTMLElement; def: TextContainerDef; lines: string[] }>();
  const nameToId = new Map<string, number>();
  const images = new Map<number, HTMLImageElement>();
  let gpsSource: 'browser' | 'replay' = 'browser';
  let gpsPoint: Omit<NavigationFix, 'timestamp'> | null = null;
  let gpsWatching = false;
  let gpsTimer: number | undefined;
  let gpsGeneration = 0;

  const faults: MockFaults = {
    createResult: null,
    rebuildOk: null,
    upgradeOk: null,
    micDenied: false,
    bridgeDelayMs: 0,
    bridgeHang: false,
  };

  const stats: MockStats = {
    createCalls: 0,
    rebuildCalls: 0,
    upgradeCalls: 0,
    upgradeFailures: 0,
    droppedGlyphs: 0,
    overflowLines: 0,
  };

  /** 一个页面生命周期只能 createStartUpPageContainer 一次。 */
  let pageCreated = false;

  // ---------- 事件推送（宿主 → SDK） ----------

  function pushToSdk(method: string, data: unknown): void {
    const w = window as unknown as { _listenEvenAppMessage?: (m: unknown) => void };
    if (typeof w._listenEvenAppMessage !== 'function') {
      log(`(SDK not loaded yet, dropping ${method} push)`);
      return;
    }
    w._listenEvenAppMessage({ type: 'listen_even_app_data', method, data });
  }

  function gpsFix(position: GeolocationPosition): NavigationFix {
    const { latitude, longitude, accuracy, heading, speed } = position.coords;
    // Each uncached browser read is a new simulator observation. Chrome emulation can reuse its position timestamp.
    return { latitude, longitude, accuracy, heading: heading ?? undefined, speed: speed ?? undefined,
      timestamp: Date.now() };
  }

  function stopGps(): boolean {
    gpsWatching = false;
    gpsGeneration++;
    window.clearTimeout(gpsTimer);
    gpsTimer = undefined;
    return true;
  }

  function pushReplayFix(): void {
    if (gpsPoint) pushToSdk('appLocationChanged', { ...gpsPoint, timestamp: Date.now() });
  }

  async function startGps(): Promise<boolean> {
    stopGps();
    const generation = gpsGeneration;
    if (gpsSource === 'replay') {
      gpsWatching = true;
      const sample = () => {
        pushReplayFix();
        gpsTimer = window.setTimeout(sample, 1000);
      };
      sample();
      return true;
    }
    const geo = navigator.geolocation;
    if (!geo) return false;
    gpsWatching = true;
    // A browser watch can emit only once while stationary. Request fresh fixes even when position stays put.
    const readFix = () => new Promise<boolean>(resolve => {
      geo.getCurrentPosition(position => {
        if (generation !== gpsGeneration) return resolve(false);
        pushToSdk('appLocationChanged', gpsFix(position));
        resolve(true);
      }, error => {
        if (generation === gpsGeneration) {
          log(`GPS: ${error.message}`);
          if (error.code === error.PERMISSION_DENIED) stopGps();
        }
        resolve(false);
      }, { enableHighAccuracy: true, timeout: 4000, maximumAge: 0 });
    });
    const poll = async () => {
      await readFix();
      if (generation === gpsGeneration) gpsTimer = window.setTimeout(poll, 2000);
    };
    const started = await readFix();
    if (generation !== gpsGeneration) return false;
    if (started) gpsTimer = window.setTimeout(poll, 2000);
    else stopGps();
    return started;
  }

  function pushHubEvent(type: string, jsonData: Record<string, unknown>): void {
    pushToSdk('evenHubEvent', { type, jsonData });
  }

  function pushSysEvent(eventType: number, source: GestureSource): void {
    // 保真点：protobuf **零值字段不上线**。CLICK_EVENT=0 与 DUMMY_NULL=0 到达时是 undefined，
    // 这里同样省略，专门压测插件的"缺字段 → 归一"逻辑。
    const data: Record<string, unknown> = {};
    if (eventType !== 0) data.eventType = eventType;
    if (SRC[source] !== 0) data.eventSource = SRC[source];
    pushHubEvent('sysEvent', data);
  }

  // ---------- 眼镜屏渲染 ----------

  /**
   * 按固件语义渲染一个容器：丢弃字库外字符 → pretext 折行 → 裁到 floor(h/27) 行。
   * 每个字形单独定位在 pretext 算出的 x 偏移上，横向位置与真机一致；
   * **字形本身仍是桌面字体**（形状不保真，那是官方模拟器的活）。
   */
  function paint(entry: { el: HTMLElement; def: TextContainerDef; lines: string[] }): void {
    const { el, def } = entry;
    const pad = (def.borderWidth ?? 0) + (def.paddingLength ?? 0);
    const innerW = (def.width ?? CANVAS.width) - pad * 2;
    const maxLines = Math.max(1, Math.floor((def.height ?? LINE_HEIGHT) / LINE_HEIGHT));
    const name = def.containerName ?? String(def.containerID ?? '?');

    const { kept, dropped } = dropMissingGlyphs(def.content ?? '');
    if (dropped.length) {
      stats.droppedGlyphs += dropped.length;
      log(`! ${name}: silently dropped ${dropped.length} char(s) outside the font -> ${dropped.join(' ')}`);
    }

    const lines = wrapForFirmware(kept, innerW);
    // 交叉校验：本地折行的行数必须与官方 pretext 的 measureTextWrap 一致
    if (!kept.includes('\n')) {
      const official = measureTextWrap(kept, innerW).lineCount;
      if (kept !== '' && official !== lines.length) {
        log(`! ${name}: line count disagrees with pretext (ours ${lines.length} / official ${official})`);
      }
    }
    if (lines.length > maxLines) {
      stats.overflowLines += lines.length - maxLines;
      const capture = def.isEventCapture === 1;
      log(
        `⚠ ${name}：固件折成 ${lines.length} 行，容器只放得下 ${maxLines} 行 → 溢出 ${
          lines.length - maxLines
        } 行（isEventCapture=${capture ? 1 : 0}${capture ? '，固件会滚动' : '，直接看不见'}）`,
      );
    }
    entry.lines = lines.slice(0, maxLines);

    el.innerHTML = '';
    entry.lines.forEach((text, row) => {
      const lineEl = document.createElement('div');
      lineEl.style.cssText = `position:absolute;left:${pad}px;top:${
        pad + row * LINE_HEIGHT
      }px;height:${LINE_HEIGHT}px;white-space:pre;`;
      const chars = [...text];
      for (let i = 0; i < chars.length; i++) {
        const span = document.createElement('span');
        // 逐字形位置 = pretext 对前缀的累计宽度（含 kerning 与逐字形取整），与固件同源
        const left = getTextWidth(chars.slice(0, i).join(''));
        const w = getTextWidth(chars.slice(0, i + 1).join('')) - left;
        // **横向缩放到自己的 advance 盒**，不是塞进去居中。
        // 居中的画法会让宽于 advance 的字形溢出盒子、和邻居重叠（`Wh` 粘成一团），
        // 窄于 advance 的两侧留白 —— 字距忽宽忽窄，整行读起来像坏掉的渲染。
        // 缩放之后每个字形精确占据固件给它的 advance，代价只是字形本身横向差几个百分点。
        const bw = browserWidth(chars[i]);
        // w=0（零宽字符）就该零宽；bw=0（浏览器画不出）没有可缩放的东西，退回 1。
        const scale = bw > 0.01 ? w / bw : 1;
        span.style.cssText =
          `position:absolute;left:${left}px;top:0;` +
          `transform-origin:0 0;transform:scaleX(${scale.toFixed(4)});`;
        span.textContent = chars[i];
        lineEl.appendChild(span);
      }
      el.appendChild(lineEl);
    });
  }

  function buildScreen(textObject: TextContainerDef[], imageObject: ImageContainerDef[]): void {
    opts.screen.innerHTML = '';
    containers.clear();
    nameToId.clear();
    images.clear();
    for (const def of textObject) {
      const el = document.createElement('div');
      el.style.cssText =
        `position:absolute;left:${def.xPosition ?? 0}px;top:${def.yPosition ?? 0}px;` +
        `width:${def.width ?? CANVAS.width}px;height:${def.height ?? 0}px;overflow:hidden;` +
        // 字体与字号见 `FONT_STACK` / `FONT_SIZE` —— 逐字形缩放要按同一份值测量。
        `font-family:${FONT_STACK};font-size:${FONT_SIZE}px;line-height:${LINE_HEIGHT}px;` +
        // textColor 0~4 五级亮度是 G2 上唯一真实存在的视觉分层手段
        `opacity:${0.35 + 0.1625 * (def.textColor ?? 4)};`;
      const id = def.containerID ?? 0;
      const entry = { el, def, lines: [] as string[] };
      containers.set(id, entry);
      if (def.containerName) nameToId.set(def.containerName, id);
      opts.screen.appendChild(el);
      paint(entry);
    }
    for (const def of imageObject) {
      const image = document.createElement('img');
      image.dataset.evenNavMap = '';
      image.alt = 'Glasses navigation map';
      image.hidden = true;
      image.width = def.width ?? 0;
      image.height = def.height ?? 0;
      image.style.cssText = `position:absolute;left:${def.xPosition ?? 0}px;top:${def.yPosition ?? 0}px;` +
        'filter:sepia(1) hue-rotate(73deg) saturate(2);mix-blend-mode:screen;';
      if (def.containerName) nameToId.set(def.containerName, def.containerID ?? 0);
      images.set(def.containerID ?? 0, image);
      opts.screen.appendChild(image);
    }
  }

  function showExitOverlay(exitMode: number): void {
    const overlay = document.createElement('div');
    overlay.style.cssText =
      'position:absolute;inset:0;background:rgba(0,0,0,.82);display:flex;flex-direction:column;' +
      'align-items:center;justify-content:center;gap:14px;font-size:22px;color:#9fe8bb;z-index:5;';
    overlay.textContent = exitMode === 1 ? '插件请求退出（exitMode=1）' : '插件已退出（exitMode=0）';
    if (exitMode === 1) {
      const btn = document.createElement('button');
      btn.textContent = '确认退出';
      btn.style.cssText =
        'font-size:18px;padding:8px 20px;background:#123523;color:#39ffa0;border:1px solid #2bdc7e;border-radius:8px;cursor:pointer;';
      btn.addEventListener('click', () => {
        overlay.remove();
        opts.screen.innerHTML = '';
        containers.clear();
        images.clear();
        pageCreated = false;
        log('user confirmed exit -> pushing SYSTEM_EXIT_EVENT');
        pushHubEvent('sysEvent', { eventType: EVT.SYSTEM_EXIT });
      });
      overlay.appendChild(btn);
    }
    opts.screen.appendChild(overlay);
  }

  // ---------- 建页校验（补 SDK 自己不做的那些） ----------

  /**
   * 实测：SDK 的 `validateEvenHubPageContainer` **只**校验 zOrderIndex、textColor 与 menu，
   * 对内容长度、isEventCapture 数量、containerName 长度、几何越界一概放行。
   * 这些约束写在官方文档里、由宿主/固件执行，所以夹具必须自己兜住，否则本地永远发现不了。
   * 返回 null 表示通过，否则返回该返回给插件的错误码。
   */
  function validatePage(textObject: TextContainerDef[], imageObject: ImageContainerDef[], totalNum: number): CreateResult | null {
    const fail = (code: CreateResult, why: string): CreateResult => {
      log(`page validation failed (returned ${code}): ${why}`);
      return code;
    };
    if (totalNum < 1 || totalNum > TOTAL_MAX) return fail(1, `containerTotalNum=${totalNum} 不在 1~${TOTAL_MAX}`);
    if (textObject.length > TEXT_MAX) return fail(1, `文本容器 ${textObject.length} 个 > ${TEXT_MAX}`);
    if (textObject.length + imageObject.length !== totalNum) {
      return fail(1, `containerTotalNum=${totalNum} 与实际 ${textObject.length + imageObject.length} 个容器不符`);
    }
    const capture = textObject.filter((d) => d.isEventCapture === 1).length;
    if (capture !== 1) return fail(1, `isEventCapture=1 的容器有 ${capture} 个，必须恰好 1 个`);
    const ids = new Set<number>();
    for (const d of [...textObject, ...imageObject]) {
      const name = d.containerName ?? '';
      if (name.length > NAME_MAX) return fail(1, `containerName "${name}" 超过 ${NAME_MAX} 字符`);
      const id = d.containerID ?? 0;
      if (ids.has(id)) return fail(1, `containerID ${id} 重复`);
      ids.add(id);
      const bytes = utf8.encode('content' in d ? (d as TextContainerDef).content ?? '' : '').length;
      if (bytes > CONTENT_BYTES_LIMIT) {
        return fail(2, `${name} 内容 ${bytes} 字节 > ${CONTENT_BYTES_LIMIT}`);
      }
      const x = d.xPosition ?? 0;
      const y = d.yPosition ?? 0;
      const w = d.width ?? 0;
      const h = d.height ?? 0;
      if (x < 0 || y < 0 || x + w > CANVAS.width || y + h > CANVAS.height) {
        return fail(2, `${name} 几何 ${x},${y} ${w}×${h} 超出 ${CANVAS.width}×${CANVAS.height} 画布`);
      }
    }
    return null;
  }

  // ---------- 麦克风（getUserMedia → 16kHz s16le mono → audioEvent） ----------

  let micOpen = false;
  let micStream: MediaStream | null = null;
  let audioCtx: AudioContext | null = null;
  let processor: ScriptProcessorNode | null = null;
  let pcmCarry: number[] = [];

  /** 流式线性插值重采样器（任意输入采样率 → 16kHz）。 */
  class StreamResampler {
    private tail = new Float32Array(0);
    private pos = 0;
    constructor(
      private readonly inRate: number,
      private readonly outRate: number,
    ) {}
    push(input: Float32Array): Float32Array {
      const step = this.inRate / this.outRate;
      const buf = new Float32Array(this.tail.length + input.length);
      buf.set(this.tail, 0);
      buf.set(input, this.tail.length);
      const out: number[] = [];
      let pos = this.pos;
      while (pos + 1 < buf.length) {
        const i = Math.floor(pos);
        const frac = pos - i;
        out.push(buf[i] * (1 - frac) + buf[i + 1] * frac);
        pos += step;
      }
      const keep = Math.min(Math.floor(pos), buf.length);
      this.tail = buf.slice(keep);
      this.pos = pos - keep;
      return Float32Array.from(out);
    }
  }

  async function startMic(): Promise<boolean> {
    if (faults.micDenied) {
      log('fault injection: mic held by another app -> audioControl(true) returns false');
      return false;
    }
    if (micOpen) return true;
    try {
      micStream = await navigator.mediaDevices.getUserMedia({
        audio: { channelCount: 1, echoCancellation: true, noiseSuppression: true },
      });
    } catch (err) {
      log(`could not open the mic: ${err instanceof Error ? err.message : String(err)}`);
      return false;
    }
    audioCtx = new AudioContext();
    await audioCtx.resume();
    const source = audioCtx.createMediaStreamSource(micStream);
    const resampler = new StreamResampler(audioCtx.sampleRate, TARGET_RATE);
    processor = audioCtx.createScriptProcessor(4096, 1, 1);
    pcmCarry = [];
    processor.onaudioprocess = (ev) => {
      const resampled = resampler.push(ev.inputBuffer.getChannelData(0));
      for (let i = 0; i < resampled.length; i++) {
        const v = Math.max(-1, Math.min(1, resampled[i]));
        pcmCarry.push(Math.round(v < 0 ? v * 0x8000 : v * 0x7fff));
      }
      while (pcmCarry.length >= CHUNK_SAMPLES) {
        const samples = pcmCarry.splice(0, CHUNK_SAMPLES);
        const i16 = Int16Array.from(samples);
        // s16le 字节（typed array 在主流平台均为小端）
        const bytes = new Uint8Array(i16.buffer);
        pushHubEvent('audioEvent', { audioPcm: Array.from(bytes) });
      }
    };
    const sink = audioCtx.createGain();
    sink.gain.value = 0; // 静音回路，仅为驱动 ScriptProcessor
    source.connect(processor);
    processor.connect(sink);
    sink.connect(audioCtx.destination);
    micOpen = true;
    opts.onMicState?.(true);
    log(`mic open (input ${audioCtx.sampleRate}Hz -> 16kHz s16le mono, ~100ms per chunk)`);
    return true;
  }

  function stopMic(): boolean {
    if (!micOpen) return true;
    processor?.disconnect();
    processor = null;
    micStream?.getTracks().forEach((t) => t.stop());
    micStream = null;
    void audioCtx?.close();
    audioCtx = null;
    pcmCarry = [];
    micOpen = false;
    opts.onMicState?.(false);
    log('mic closed');
    return true;
  }

  // ---------- callHandler（SDK → 宿主） ----------

  function handleCall(envelope: CallEnvelope): unknown {
    const data = envelope.data ?? {};
    switch (envelope.method) {
      case 'createStartUpPageContainer': {
        stats.createCalls += 1;
        const textObject = (data.textObject as TextContainerDef[] | undefined) ?? [];
        const imageObject = (data.imageObject as ImageContainerDef[] | undefined) ?? [];
        const total = Number(data.containerTotalNum ?? (textObject.length + imageObject.length));
        if (faults.createResult !== null) {
          log(`fault injection: createStartUpPageContainer -> ${faults.createResult}`);
          return faults.createResult;
        }
        if (pageCreated) {
          // 官方：一个页面生命周期内只能调一次，之后必须走 rebuildPageContainer
          log('createStartUpPageContainer called twice -> 1 (invalid). Real hardware fails the same way; use rebuild.');
          return 1;
        }
        const bad = validatePage(textObject, imageObject, total);
        if (bad !== null) return bad;
        buildScreen(textObject, imageObject);
        pageCreated = true;
        log(`createStartUpPageContainer: ${textObject.length} text containers -> 0 (success)`);
        return 0;
      }
      case 'rebuildPageContainer': {
        stats.rebuildCalls += 1;
        const textObject = (data.textObject as TextContainerDef[] | undefined) ?? [];
        const imageObject = (data.imageObject as ImageContainerDef[] | undefined) ?? [];
        const total = Number(data.containerTotalNum ?? (textObject.length + imageObject.length));
        if (faults.rebuildOk !== null) {
          log(`fault injection: rebuildPageContainer -> ${String(faults.rebuildOk)}`);
          return faults.rebuildOk;
        }
        if (!pageCreated) {
          log('rebuildPageContainer called before createStartUpPageContainer -> false');
          return false;
        }
        if (validatePage(textObject, imageObject, total) !== null) return false;
        buildScreen(textObject, imageObject);
        log(`rebuildPageContainer: ${textObject.length} text, ${imageObject.length} image -> true`);
        return true;
      }
      case 'updateImageRawData': {
        const id = Number(data.containerID ?? nameToId.get(String(data.containerName ?? '')));
        const image = images.get(id);
        if (!image) return 3;
        const bytes = data.imageData;
        let encoded = typeof bytes === 'string' ? bytes.replace(/^data:image\/png;base64,/, '') : '';
        if (Array.isArray(bytes) && bytes.length <= 256 * 1024) {
          const chunks: string[] = [];
          for (let offset = 0; offset < bytes.length; offset += 8192) {
            chunks.push(String.fromCharCode(...bytes.slice(offset, offset + 8192)));
          }
          encoded = btoa(chunks.join(''));
        }
        if (!encoded.startsWith('iVBORw0KGgo')) return 1;
        if (id === nameToId.get('navMap')) {
          const png = Uint8Array.from(atob(encoded), char => char.charCodeAt(0));
          if (!isG2Png(png, image.width, image.height)) return 1;
        }
        image.src = `data:image/png;base64,${encoded}`;
        image.hidden = false;
        return 0;
      }
      case 'textContainerUpgrade': {
        stats.upgradeCalls += 1;
        if (faults.upgradeOk !== null) {
          if (!faults.upgradeOk) stats.upgradeFailures += 1;
          log(`fault injection: textContainerUpgrade -> ${String(faults.upgradeOk)}`);
          return faults.upgradeOk;
        }
        const id = Number(data.containerID ?? nameToId.get(String(data.containerName ?? '')));
        const entry = containers.get(id);
        if (!entry) {
          stats.upgradeFailures += 1;
          log(`textContainerUpgrade: unknown container ${String(data.containerID)}/${String(data.containerName)} -> false`);
          return false;
        }
        const content = String(data.content ?? '');
        // textContainerUpgrade 的官方上限是 2000 字符，比建页宽松一倍
        const bytes = utf8.encode(content).length;
        if (bytes > CONTENT_BYTES_LIMIT * 2) {
          stats.upgradeFailures += 1;
          log(`textContainerUpgrade: content ${bytes} bytes over the limit -> false`);
          return false;
        }
        entry.def = { ...entry.def, content };
        paint(entry);
        return true;
      }
      case 'audioControl': {
        const isOpen = Boolean(data.isOpen);
        return isOpen ? startMic() : stopMic();
      }
      case 'imuControl':
        log(`imuControl(${JSON.stringify(data)}): the mock produces no IMU data`);
        return true;
      case 'shutDownPageContainer': {
        const exitMode = Number(data.exitMode ?? 0);
        log(`shutDownPageContainer(exitMode=${exitMode})`);
        stopMic();
        stopGps();
        showExitOverlay(exitMode);
        return true;
      }
      case 'setLocalStorage':
        window.localStorage.setItem(STORAGE_PREFIX + String(data.key), String(data.value ?? ''));
        return true;
      case 'getLocalStorage':
        return window.localStorage.getItem(STORAGE_PREFIX + String(data.key)) ?? '';
      case 'getUserInfo':
        return { uid: 1, name: 'Harness 用户', avatar: '', country: 'CN' };
      case 'getAppLocation': {
        if (gpsSource === 'replay') return gpsPoint ? { ...gpsPoint, timestamp: Date.now() } : null;
        const geo = navigator.geolocation;
        if (!geo) return null;
        return new Promise(resolve => geo.getCurrentPosition(
          fix => resolve({ latitude: fix.coords.latitude, longitude: fix.coords.longitude,
                           accuracy: fix.coords.accuracy, timestamp: fix.timestamp }),
          () => resolve(null),
          { enableHighAccuracy: false, timeout: 2500, maximumAge: 0 },
        ));
      }
      case 'startAppLocationUpdates':
        return startGps();
      case 'stopAppLocationUpdates':
        return stopGps();
      case 'getGlassesInfo':
        // bridge.getDeviceInfo() 走的就是这个方法（实测），返回 DeviceInfo 的 JSON 形状
        return { model: 'g2', sn: 'MOCK-G2-0001', status: { ...deviceStatus } };
      default:
        log(`unimplemented host method: ${envelope.method}`);
        throw new Error(`mock: unsupported method ${envelope.method}`);
    }
  }

  let deviceStatus: Record<string, unknown> = {
    sn: 'MOCK-G2-0001',
    connectType: 'connected',
    isWearing: true,
    batteryLevel: 86,
    isCharging: false,
    isInCase: false,
  };

  /** R1 戒指：**sn 与眼镜不同，其余字段形状完全一样** —— 这正是坑所在。 */
  let ringStatus: Record<string, unknown> = {
    sn: 'MOCK-R1-0002',
    connectType: 'connected',
    isWearing: true,
    batteryLevel: 41,
    isCharging: false,
    isInCase: false,
  };

  (window as unknown as Record<string, unknown>).flutter_inappwebview = {
    callHandler(name: string, raw: unknown): unknown {
      if (name !== 'evenAppMessage') {
        throw new Error(`mock: unknown handler ${name}`);
      }
      const envelope = (typeof raw === 'string' ? JSON.parse(raw) : raw) as CallEnvelope;
      if (envelope.type !== 'call_even_app_method') {
        throw new Error(`mock: unknown message type ${envelope.type}`);
      }
      // 故障注入：模拟 BLE 卡死（永不 settle）——插件必须靠自己的 5s 超时兜住
      if (faults.bridgeHang) {
        log(`fault injection: ${envelope.method} never returns (simulating a BLE hang)`);
        return new Promise(() => {});
      }
      if (faults.bridgeDelayMs > 0) {
        return new Promise((resolve) => {
          window.setTimeout(() => resolve(handleCall(envelope)), faults.bridgeDelayMs);
        });
      }
      return handleCall(envelope);
    },
  };

  // ---------- WebSocket 跟踪（断网模拟） ----------

  const liveSockets = new Set<WebSocket>();
  const NativeWebSocket = window.WebSocket;
  const TrackedWebSocket = class extends NativeWebSocket {
    constructor(url: string | URL, protocols?: string | string[]) {
      super(url, protocols);
      liveSockets.add(this);
      this.addEventListener('close', () => liveSockets.delete(this));
    }
  };
  (window as unknown as Record<string, unknown>).WebSocket = TrackedWebSocket;

  log('host mock installed (flutter_inappwebview.callHandler ready; glyphs and wrapping via official pretext)');

  return {
    setLocationSource(source) {
      if (gpsSource === source) return;
      gpsSource = source;
      if (gpsWatching) void startGps();
    },
    pushLocation(point) {
      gpsPoint = point;
      if (gpsSource === 'replay' && gpsWatching) {
        pushReplayFix();
      }
    },
    simulateGesture(kind: GestureKind, source: GestureSource = 'glassesR') {
      const code = GESTURE_EVENT[kind];
      log(`sysEvent: ${kind} / ${source} (eventType=${code === 0 ? 'omitted' : code})`);
      pushSysEvent(code, source);
    },
    simulateForegroundExit() {
      log('FOREGROUND_EXIT_EVENT(5): overlay closed, page still mounted -- the plugin must not drop the WS');
      pushHubEvent('sysEvent', { eventType: EVT.FOREGROUND_EXIT });
    },
    simulateForegroundEnter() {
      log('FOREGROUND_ENTER_EVENT(4): back in the foreground');
      pushHubEvent('sysEvent', { eventType: EVT.FOREGROUND_ENTER });
    },
    simulateExit(abnormal = false) {
      const code = abnormal ? EVT.ABNORMAL_EXIT : EVT.SYSTEM_EXIT;
      log(`${abnormal ? 'ABNORMAL' : 'SYSTEM'}_EXIT_EVENT(${code}): a real teardown`);
      pushHubEvent('sysEvent', { eventType: code });
    },
    killSockets() {
      const n = liveSockets.size;
      for (const ws of [...liveSockets]) ws.close();
      log(`network drop: closed ${n} WebSocket(s)`);
      return n;
    },
    pushDeviceStatus(partial?: Record<string, unknown>) {
      deviceStatus = { ...deviceStatus, ...partial };
      log(`glasses deviceStatusChanged: battery ${String(deviceStatus.batteryLevel)}%`);
      pushToSdk('deviceStatusChanged', { ...deviceStatus });
    },
    pushRingStatus(partial?: Record<string, unknown>) {
      ringStatus = { ...ringStatus, ...partial };
      log(`ring deviceStatusChanged: battery ${String(ringStatus.batteryLevel)}% (must not count as glasses telemetry)`);
      pushToSdk('deviceStatusChanged', { ...ringStatus });
    },
    screenText() {
      const out: Record<string, string[]> = {};
      for (const [id, entry] of containers) {
        out[entry.def.containerName ?? String(id)] = entry.lines;
      }
      return out;
    },
    get micOpen() {
      return micOpen;
    },
    faults,
    stats,
  };
}
