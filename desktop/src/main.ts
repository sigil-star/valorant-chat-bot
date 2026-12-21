import "./styles.css";
import { invoke } from "@tauri-apps/api/core";
import { getCurrentWindow } from "@tauri-apps/api/window";
import { openUrl } from "@tauri-apps/plugin-opener";

type DeskSettings = {
  sending: boolean;
  targetChat: string;
  allowTriggersFrom: string;
  bannerSpeed: string;
  loops: number;
  cooldownUser: number;
  disabledCommands: string[];
  logEnabled: boolean;
  henrikConfigured: boolean;
  henrikKeyHint: string;
  henrikApiKey: string;
  clearHenrikKey: boolean;
};

type RuntimeStatus = {
  attached: boolean;
  riotLockfile: boolean;
  /** false = Riot is running but wasn't started through our proxy (chat can't work). */
  proxyActive?: boolean;
  /** Riot's chat is connected through the proxy. */
  proxyChat?: boolean;
  /** This PC can't resolve the proxy's chat hostname (router / DNS filter). */
  chatBlocked?: boolean;
  /** Why Riot's chat didn't get through the proxy. */
  chatError?: string;
  /** Why the proxy the app started stopped, if it failed. */
  launchError?: string;
  valorantRunning?: boolean;
  gameName: string;
  gameTag: string;
  valorantPhase: string;
  chatReady: boolean;
  chatTarget: string;
  dryRun: boolean;
  lastError: string;
  lastEvent: string;
  hint: string;
};

type ChatCommand = { name: string; group: string; help: string };
type View = "home" | "commands" | "settings" | "about";

const GROUPS: [string, string][] = [
  ["banner", "banner"],
  ["callouts", "callouts"],
  ["art", "art"],
  ["mini", "one-line"],
  ["games", "games"],
  ["text", "text"],
  ["stats", "stats"],
];

const appEl = document.querySelector<HTMLDivElement>("#app")!;

/** Backend call with a timeout and a readable error message. */
async function call<T>(cmd: string, args?: Record<string, unknown>, timeoutMs = 15000): Promise<T> {
  let timer: number | undefined;
  const timeout = new Promise<never>((_, reject) => {
    timer = window.setTimeout(() => reject(new Error(`${cmd} timed out`)), timeoutMs);
  });
  try {
    return await Promise.race([invoke<T>(cmd, args), timeout]);
  } catch (err) {
    throw new Error(errText(err));
  } finally {
    clearTimeout(timer);
  }
}

function errText(err: unknown): string {
  const raw = err instanceof Error ? err.message : typeof err === "string" ? err : JSON.stringify(err);
  return (raw || "unknown error").replace(/\s+/g, " ").slice(0, 140);
}


const win = getCurrentWindow();

const icons = {
  min: `<svg viewBox="0 0 24 24"><path d="M6 12h12"/></svg>`,
  close: `<svg viewBox="0 0 24 24"><path d="M7 7l10 10"/><path d="M17 7 7 17"/></svg>`,
  back: `<svg viewBox="0 0 24 24"><path d="M15 6l-6 6 6 6"/></svg>`,
};

// ── state ──
const THEME_KEY = "valorant-chat-theme";
const AUTO_KEY = "valorant-chat-auto-connect";
let autoConnect = localStorage.getItem(AUTO_KEY) !== "off";
let theme: "dark" | "light" = localStorage.getItem(THEME_KEY) === "light" ? "light" : "dark";
document.documentElement.setAttribute("data-theme", theme);

let settings: DeskSettings = {
  sending: true,
  targetChat: "all",
  allowTriggersFrom: "anyone",
  bannerSpeed: "normal",
  loops: 2,
  cooldownUser: 8,
  disabledCommands: [],
  logEnabled: true,
  henrikConfigured: false,
  henrikKeyHint: "",
  henrikApiKey: "",
  clearHenrikKey: false,
};
let runtime: RuntimeStatus = {
  attached: false,
  riotLockfile: false,
  gameName: "",
  gameTag: "",
  valorantPhase: "",
  chatReady: false,
  chatTarget: "",
  dryRun: true,
  lastError: "",
  lastEvent: "",
  hint: "",
};
let commands: ChatCommand[] = [];
let view: View = "home";
let busy = false; // launching / starting / stopping
let userStopped = false; // user pressed stop: don't auto-attach again
let launching = false;
let launchStartedAt = 0;
let flash = "";
let flashIsError = false;
let confirmRestart = false; // first click on "restart valorant" asks to confirm
let pollFailures = 0;
let startFailures = 0; // consecutive bot start failures; auto-attach pauses at 3
let startError = "";
let commandsError = "";
let polling = false;

// ── status line ──
function status(): { tone: "off" | "warn" | "on"; title: string; sub: string } {
  if (pollFailures >= 3) return { tone: "off", title: "can't read bot status", sub: "retrying…" };
  if (launching && !runtime.riotLockfile) return { tone: "warn", title: "launching valorant…", sub: "" };
  if (runtime.launchError && !runtime.riotLockfile) return { tone: "off", title: "riot didn't start", sub: runtime.launchError };
  if (!runtime.riotLockfile && runtime.valorantRunning) {
    return { tone: "off", title: "riot client closed while valorant is running", sub: "restart both here when your match is over" };
  }
  if (!runtime.riotLockfile) return { tone: "off", title: "valorant is closed", sub: "" };
  if (launching) return { tone: "warn", title: "restarting through the app…", sub: "" };
  if (openedOutside()) {
    return runtime.valorantRunning
      ? { tone: "off", title: "valorant was opened outside the app", sub: "restart it here so chat works" }
      : { tone: "off", title: "riot client was opened outside the app", sub: "restart it here so chat works" };
  }
  if (runtime.chatBlocked) {
    return { tone: "off", title: "your network blocks the app's chat address", sub: "fix adds one line to your hosts file (asks for admin)" };
  }
  if (chatFailed()) return { tone: "off", title: "riot chat didn't connect through the app", sub: `${runtime.chatError} · restart riot` };
  if (!runtime.attached) {
    if (busy) return { tone: "warn", title: "starting…", sub: "" };
    if (startFailures >= 3) return { tone: "off", title: "bot keeps crashing", sub: startError };
    return { tone: "off", title: "bot stopped", sub: startError || who() };
  }
  const sub = [who(), phaseName(runtime.valorantPhase)].filter(Boolean).join(" · ");
  if (runtime.proxyActive && !runtime.proxyChat) {
    return { tone: "warn", title: "waiting for riot chat…", sub: "log in to riot · if this stays, restart riot from here" };
  }
  if (runtime.lastError) return { tone: "warn", title: runtime.lastError.slice(0, 60), sub };
  if (!runtime.chatReady) return { tone: "warn", title: "waiting for a match", sub };
  if (runtime.dryRun) return { tone: "warn", title: "ready · test mode (not sending)", sub };
  return { tone: "on", title: `ready · ${runtime.chatTarget || settings.targetChat} chat`, sub };
}

function phaseName(p: string) {
  const names: Record<string, string> = {
    MENUS: "in menus",
    PREGAME: "agent select",
    INGAME: "in match",
    IN_PROGRESS: "in match",
  };
  return names[(p || "").toUpperCase()] ?? (p || "").toLowerCase().replaceAll("_", " ");
}

function openedOutside() {
  return runtime.riotLockfile && runtime.proxyActive === false;
}

/** The proxy saw Riot's chat try to connect and fail. */
function chatFailed() {
  return runtime.riotLockfile && !!runtime.proxyActive && !runtime.proxyChat && !!runtime.chatError;
}

function who() {
  return runtime.gameName ? `${runtime.gameName}${runtime.gameTag ? "#" + runtime.gameTag : ""}` : "";
}

function primaryButton() {
  if (runtime.chatBlocked && !launching) {
    return `<button class="btn" data-action="fix-dns" ${busy ? "disabled" : ""}>${busy ? "…" : "fix"}</button>`;
  }
  if (openedOutside() || chatFailed() || (runtime.valorantRunning && !runtime.riotLockfile) || (launching && runtime.riotLockfile)) {
    if (launching) return `<button class="btn" disabled>…</button>`;
    if (!runtime.valorantRunning) return `<button class="btn" data-action="launch">restart riot client</button>`;
    return confirmRestart
      ? `<button class="btn" data-action="launch">close game &amp; restart</button>`
      : `<button class="btn" data-action="confirm-restart">restart valorant</button>`;
  }
  if (!runtime.riotLockfile) {
    return `<button class="btn" data-action="launch" ${launching ? "disabled" : ""}>${launching ? "…" : "launch"}</button>`;
  }
  return `<button class="btn" data-action="${runtime.attached ? "stop" : "start"}" ${busy ? "disabled" : ""}>${
    busy ? "…" : runtime.attached ? "stop" : "start"
  }</button>`;
}

// ── views ──
function homeView() {
  const st = status();
  const on = commands.filter((c) => !settings.disabledCommands.includes(c.name)).length;
  return `
    <section class="hero" data-tone="${st.tone}">
      <div class="hero__text">
        <p class="hero__title">${esc(st.title)}</p>
        <p class="hero__sub">${esc(st.sub || (runtime.attached ? runtime.lastEvent || "type ;help in game chat" : ""))}</p>
      </div>
      ${primaryButton()}
    </section>
    <nav class="links">
      <button class="link" data-view="commands">commands <span>${commands.length ? `${on}/${commands.length}` : ""}</span></button>
      <button class="link" data-view="settings">settings <span>${settings.sending ? "" : "test mode"}</span></button>
      <button class="link link--end" data-view="about">about</button>
    </nav>`;
}

function commandsView() {
  const off = new Set(settings.disabledCommands);
  const noKey = !settings.henrikConfigured;
  const groups = GROUPS.map(([g, title]) => {
    const items = commands.filter((c) => c.group === g);
    if (!items.length) return "";
    const chips = items
      .map((c) => {
        const dim = g === "stats" && noKey && c.name !== "roster";
        return `<button class="chip ${off.has(c.name) ? "is-off" : ""} ${dim ? "is-dim" : ""}" data-cmd="${c.name}" title="${esc(c.help)}${dim ? " · needs a HenrikDev key (settings)" : ""}">${c.name}</button>`;
      })
      .join("");
    return `<div class="group"><span class="group__title">${title}</span><div class="chips">${chips}</div></div>`;
  }).join("");
  const empty = commandsError
    ? `<p class="muted">couldn't load commands: ${esc(commandsError)} <button class="link" data-action="reload-commands">retry</button></p>`
    : `<p class="muted">loading…</p>`;
  return `${header("commands", "click to turn off")}<div class="scroll">${groups || empty}</div>`;
}

function settingsView() {
  const key =
    settings.henrikConfigured
      ? `<span class="key-saved">saved ${esc(settings.henrikKeyHint)}</span><button class="link" data-action="clear-key">remove</button>`
      : `<input type="password" class="field" data-key placeholder="paste key for stats" autocomplete="off" spellcheck="false" />
         <button class="link" data-action="get-key">get</button>`;
  return `
    ${header("settings", "")}
    <div class="scroll form">
      ${row("send to chat", toggle("sending", settings.sending))}
      ${row("chat", select("targetChat", [["all", "all"], ["team", "team"], ["party", "party"]]))}
      ${row("who can use", select("allowTriggersFrom", [["anyone", "anyone"], ["team", "team"], ["self", "only me"]]))}
      ${row("banner speed", select("bannerSpeed", [["slow", "slow"], ["normal", "normal"], ["fast", "fast"]]))}
      ${row("loops", select("loops", [["1", "1×"], ["2", "2×"], ["3", "3×"], ["4", "4×"], ["5", "5×"]]))}
      ${row("cooldown", `<input class="field field--num" type="number" min="0" max="120" data-field="cooldownUser" value="${settings.cooldownUser}" /> s`)}
      ${row("HenrikDev key", key)}
      ${row("chat log", toggle("logEnabled", settings.logEnabled))}
      ${row("start riot with app", `<button class="link" data-action="auto-connect">${autoConnect ? "on" : "off"}</button>`)}
      ${row("theme", `<button class="link" data-action="theme">${theme}</button>`)}
    </div>`;
}

const CREDITS: [string, string, string][] = [
  ["made by", "dsk.wtf", "https://dsk.wtf"],
  ["jett art", "kuro_momo3 on X", "https://x.com/kuro_momo3"],
  ["chat proxy", "Deceive by molenzwiebel", "https://github.com/molenzwiebel/Deceive"],
  ["stats", "HenrikDev API", "https://docs.henrikdev.xyz"],
];

function aboutView() {
  const rows = CREDITS.map(([label, name, url]) =>
    row(label, `<button class="link" data-url="${url}">${esc(name)}</button>`),
  ).join("");
  return `${header("about", "")}<div class="scroll form">${rows}</div>`;
}

function header(title: string, hint: string) {
  return `<div class="head"><button class="icon-btn" data-view="home" title="Back">${icons.back}</button><span class="head__title">${title}</span><span class="muted">${hint}</span></div>`;
}
function row(label: string, control: string) {
  return `<div class="row"><span class="row__label">${label}</span><span class="row__ctl">${control}</span></div>`;
}
function toggle(field: "sending" | "logEnabled", on: boolean) {
  return `<button class="toggle" role="switch" aria-checked="${on}" data-switch="${field}"></button>`;
}
function select(field: keyof DeskSettings, opts: [string, string][]) {
  const cur = String(settings[field]);
  return `<select class="field" data-field="${field}">${opts
    .map(([v, l]) => `<option value="${v}" ${cur === v ? "selected" : ""}>${l}</option>`)
    .join("")}</select>`;
}
function esc(s: string) {
  return s.replaceAll("&", "&amp;").replaceAll("<", "&lt;").replaceAll(">", "&gt;").replaceAll('"', "&quot;");
}

let lastHtml = "";

function body() {
  if (view === "about") return aboutView();
  return view === "commands" ? commandsView() : view === "settings" ? settingsView() : homeView();
}

function render() {
  let html: string;
  try {
    html = body();
  } catch (err) {
    // A rendering bug must never leave a blank window.
    console.error(err);
    html = `<p class="muted">something broke: ${esc(errText(err))}</p><button class="link" data-view="home">back</button>`;
  }
  let shell = appEl.querySelector<HTMLElement>(".shell");
  if (!shell) {
    appEl.innerHTML = `
      <div class="shell">
        <div class="shell__art" aria-hidden="true"></div>
        <header class="titlebar">
          <span class="titlebar__brand">valorant chat</span>
          <span class="flash"></span>
          <button class="icon-btn" data-action="minimize" title="Minimize">${icons.min}</button>
          <button class="icon-btn icon-btn--danger" data-action="close" title="Close">${icons.close}</button>
        </header>
        <main class="main"></main>
      </div>`;
    shell = appEl.querySelector<HTMLElement>(".shell")!;
    shell.querySelectorAll<HTMLElement>(".titlebar [data-action]").forEach(bindAction);
    // Move the window from anywhere on the bar except its buttons.
    shell.querySelector(".titlebar")!.addEventListener("mousedown", (e) => {
      const ev = e as MouseEvent;
      if (ev.button !== 0 || (ev.target as HTMLElement).closest("button")) return;
      ev.preventDefault();
      win.startDragging().catch((err) => setFlash(`can't move window: ${errText(err)}`, true));
    });
  }
  paintFlash();
  // Skip identical redraws: replacing buttons every poll would eat clicks.
  if (html === lastHtml) return;
  lastHtml = html;
  const main = shell.querySelector<HTMLElement>(".main")!;
  main.innerHTML = html;
  bind(main);
}

function setFlash(text: string, isError = false) {
  flash = text;
  flashIsError = isError;
  paintFlash();
  if (text) setTimeout(() => flash === text && setFlash(""), isError ? 6000 : 2000);
}

function paintFlash() {
  const el = appEl.querySelector<HTMLElement>(".flash");
  if (!el) return;
  el.textContent = flash;
  el.title = flash;
  el.classList.toggle("is-error", flashIsError);
}

// ── events ──
function bindAction(el: HTMLElement) {
  el.addEventListener("click", () => {
    onAction(el.dataset.action!).catch((err) => setFlash(errText(err), true));
  });
}

function bind(root: HTMLElement) {
  root.querySelectorAll<HTMLElement>("[data-action]").forEach(bindAction);
  root.querySelectorAll<HTMLElement>("[data-url]").forEach((el) =>
    el.addEventListener("click", () => {
      const url = el.dataset.url!;
      openUrl(url).catch(() => setFlash(`open ${url} in your browser`, true));
    }),
  );
  root.querySelectorAll<HTMLElement>("[data-view]").forEach((el) =>
    el.addEventListener("click", () => {
      view = el.dataset.view as View;
      render();
    }),
  );
  root.querySelectorAll<HTMLButtonElement>("[data-switch]").forEach((el) =>
    el.addEventListener("click", () => {
      const f = el.dataset.switch as "sending" | "logEnabled";
      settings[f] = !settings[f];
      el.setAttribute("aria-checked", String(settings[f]));
      lastHtml = ""; // DOM edited by hand: next render must redraw
      void persist();
    }),
  );
  root.querySelectorAll<HTMLButtonElement>("[data-cmd]").forEach((el) =>
    el.addEventListener("click", () => {
      const off = new Set(settings.disabledCommands);
      const n = el.dataset.cmd!;
      off.has(n) ? off.delete(n) : off.add(n);
      settings.disabledCommands = [...off];
      el.classList.toggle("is-off", off.has(n));
      lastHtml = "";
      void persist();
    }),
  );
  root.querySelectorAll<HTMLSelectElement | HTMLInputElement>("[data-field]").forEach((el) =>
    el.addEventListener("change", () => {
      const f = el.dataset.field!;
      if (f === "cooldownUser") {
        const n = Math.round(Number(el.value));
        settings.cooldownUser = Number.isFinite(n) ? Math.min(120, Math.max(0, n)) : 8;
        el.value = String(settings.cooldownUser);
      }
      else if (f === "loops") settings.loops = Math.min(5, Math.max(1, Number(el.value) || 2));
      else (settings as Record<string, unknown>)[f] = el.value;
      lastHtml = "";
      void persist();
    }),
  );
  const keyEl = root.querySelector<HTMLInputElement>("[data-key]");
  const saveKey = () => {
    const k = keyEl!.value.trim();
    if (!k) return;
    if (k.length < 16 || /\s/.test(k)) {
      setFlash("that doesn't look like a HenrikDev key", true);
      return;
    }
    settings.henrikApiKey = k;
    void persist(true);
  };
  keyEl?.addEventListener("keydown", (e) => e.key === "Enter" && saveKey());
  keyEl?.addEventListener("paste", () => setTimeout(saveKey, 0));
}

async function onAction(action: string) {
  if (action === "minimize") return win.minimize();
  if (action === "close") return win.close();
  if (action === "launch") {
    confirmRestart = false;
    return launch();
  }
  if (action === "fix-dns") return fixChatDns();
  if (action === "confirm-restart") {
    // Restarting closes the user's game: make them click twice.
    confirmRestart = true;
    render();
    window.setTimeout(() => {
      if (confirmRestart) {
        confirmRestart = false;
        renderLive();
      }
    }, 5000);
    return;
  }
  if (action === "start") {
    userStopped = false;
    startFailures = 0;
    startError = "";
    return start();
  }
  if (action === "reload-commands") return loadCommands();
  if (action === "stop") {
    userStopped = true;
    return stop();
  }
  if (action === "get-key") return openUrl("https://api.henrikdev.xyz/dashboard/").catch(() => setFlash("open api.henrikdev.xyz/dashboard in your browser", true));
  if (action === "clear-key") {
    settings.clearHenrikKey = true;
    return persist(true);
  }
  if (action === "auto-connect") {
    autoConnect = !autoConnect;
    localStorage.setItem(AUTO_KEY, autoConnect ? "on" : "off");
    if (!autoConnect) clearTimeout(retryTimer);
    return render();
  }
  if (action === "theme") {
    theme = theme === "dark" ? "light" : "dark";
    localStorage.setItem(THEME_KEY, theme);
    document.documentElement.setAttribute("data-theme", theme);
    render();
  }
}

// ── backend ──
let restartTimer: number | undefined;
let saving: Promise<void> = Promise.resolve();

/** Save (one at a time); if the bot is running, restart it so changes apply. */
function persist(rerender = false): Promise<void> {
  saving = saving.then(async () => {
    try {
      await call("save_settings", { settings });
      setFlash("saved");
      if (runtime.attached) {
        clearTimeout(restartTimer);
        restartTimer = window.setTimeout(async () => {
          await stop(true);
          await start();
        }, 1200);
      }
    } catch (err) {
      setFlash(`not saved: ${errText(err)}`, true);
      rerender = true;
    }
    // Always re-read what is really on disk, so the window never shows unsaved state.
    try {
      settings = { ...settings, ...(await call<DeskSettings>("get_settings")) };
    } catch {
      /* keep what we have */
    }
    settings.henrikApiKey = "";
    settings.clearHenrikKey = false;
    if (rerender) render();
  });
  return saving;
}

async function fixChatDns() {
  busy = true;
  render();
  try {
    const ok = await invoke<boolean>("fix_chat_dns");
    if (ok) setFlash("fixed · now restart riot from here");
    else setFlash("still blocked · see troubleshooting in the readme", true);
  } catch (err) {
    setFlash(errText(err), true);
  } finally {
    busy = false;
    await poll();
    render();
  }
}

let autoChecked = false; // only when the app opens, so closing Riot later stays closed
let autoTries = 0;
let retryTimer: number | undefined;
const AUTO_MAX = 3;

function retryLaunch(reason: string) {
  launching = false;
  if (autoTries >= AUTO_MAX) {
    setFlash(`couldn't restart riot after ${AUTO_MAX} tries: ${reason}`, true);
    render();
    return;
  }
  setFlash(`${reason}, retrying in 5s`, true);
  render();
  clearTimeout(retryTimer);
  retryTimer = window.setTimeout(() => void autoLaunch(), 5000);
}

async function autoLaunch() {
  const unneeded = () =>
    !autoConnect || launching || busy || runtime.valorantRunning || runtime.chatBlocked ||
    (runtime.riotLockfile && !openedOutside() && !chatFailed());
  if (unneeded()) return;
  // Restarting Riot closes its games. If that can't be ruled out, leave it to the button.
  let game: string;
  try {
    game = await call<string>("running_riot_game", undefined, 10000);
  } catch {
    return;
  }
  if (game) return setFlash(`${game} is running, so riot wasn't restarted`);
  if (unneeded()) return;
  autoTries += 1;
  await launch(true);
}

async function launch(auto = false) {
  clearTimeout(retryTimer);
  launching = true;
  launchStartedAt = Date.now();
  userStopped = false;
  render();
  const startedAt = launchStartedAt;
  try {
    await call("launch_valorant", undefined, 20000);
    // Give up on the "launching" state if Riot never shows up.
    window.setTimeout(() => {
      if (launching && launchStartedAt === startedAt && !(runtime.riotLockfile && runtime.proxyActive !== false)) {
        if (auto) return retryLaunch("riot didn't come back linked");
        launching = false;
        setFlash("valorant didn't start (see logs/proxy.err.log)", true);
        render();
      }
    }, 90000);
  } catch (err) {
    // the proxy itself failed, so trying again won't help
    launching = false;
    setFlash(errText(err), true);
    render();
  }
}

async function start() {
  if (busy) return;
  busy = true;
  renderLive();
  try {
    runtime = { ...runtime, ...(await call<RuntimeStatus>("start_hub", undefined, 20000)) };
    if (runtime.attached) {
      startFailures = 0;
      startError = "";
    } else {
      startFailures += 1;
    }
  } catch (err) {
    startFailures += 1;
    startError = errText(err);
  }
  busy = false;
  renderLive();
}

async function stop(quiet = false) {
  busy = true;
  if (!quiet) renderLive();
  try {
    runtime = { ...runtime, ...(await call<RuntimeStatus>("stop_hub")) };
  } catch (err) {
    setFlash(`couldn't stop: ${errText(err)}`, true);
  }
  busy = false;
  if (!quiet) renderLive();
}

/** Status polling only redraws the home view, so typing elsewhere is never wiped. */
function renderLive() {
  if (view === "home") render();
}

async function poll() {
  if (polling) return; // never stack polls if the backend is slow
  polling = true;
  try {
    runtime = { ...runtime, ...(await call<RuntimeStatus>("get_runtime_status", undefined, 8000)) };
    pollFailures = 0;
  } catch (err) {
    pollFailures += 1;
    if (pollFailures === 3) setFlash(errText(err), true);
    renderLive();
    return;
  } finally {
    polling = false;
  }
  // A proxy that died won't start Riot: stop waiting, and don't retry what can't work.
  if (launching && runtime.launchError) {
    launching = false;
    autoTries = AUTO_MAX;
    clearTimeout(retryTimer);
  }
  // The new proxy is up within a second while the old Riot is still closing,
  // so give the restart a few seconds before trusting "riot + proxy" again.
  if (launching && runtime.riotLockfile && runtime.proxyActive !== false && Date.now() - launchStartedAt > 8000) {
    launching = false;
  }
  if (!runtime.riotLockfile) {
    userStopped = false;
    startFailures = 0;
  }
  if (!autoChecked) {
    autoChecked = true;
    await autoLaunch(); // decide this before attaching the bot below
  }
  // Seamless: attach whenever Riot is running, unless the user stopped it
  // or the bot crashed three times in a row.
  if (
    runtime.riotLockfile &&
    !openedOutside() &&
    !launching &&
    !runtime.attached &&
    !busy &&
    !userStopped &&
    startFailures < 3
  ) {
    void start();
  }
  renderLive();
}

async function loadCommands() {
  commandsError = "";
  try {
    const list = await call<ChatCommand[]>("list_commands", undefined, 20000);
    commands = Array.isArray(list) ? list.filter((c) => c && typeof c.name === "string") : [];
    if (!commands.length) commandsError = "empty list";
  } catch (err) {
    commandsError = errText(err);
  }
  render();
}

async function init() {
  // Anything unexpected shows in the top bar instead of silently breaking the window.
  window.addEventListener("error", (e) => setFlash(`error: ${errText(e.error ?? e.message)}`, true));
  window.addEventListener("unhandledrejection", (e) => setFlash(`error: ${errText(e.reason)}`, true));
  render();
  try {
    settings = { ...settings, ...(await call<DeskSettings>("get_settings")) };
  } catch (err) {
    setFlash(`settings: ${errText(err)}`, true);
  }
  await Promise.all([loadCommands(), poll()]);
  render();
  setInterval(() => void poll(), 2000);
}

void init();
