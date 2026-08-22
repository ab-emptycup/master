import { showOverlay, hideOverlay, removeOverlay } from './overlay';
import { buildSelector } from './selector';
import type { ElementDescriptor } from '../shared/protocol';
import type { Rect, Point } from '../shared/geometry';

let inspecting = false;
let lockedElement: Element | null = null;
let lockedRect: Rect | null = null;
let lastPointer: Point = { x: 0, y: 0 };

function onMouseMove(e: MouseEvent): void {
  if (lockedElement) return;
  lastPointer = { x: e.clientX, y: e.clientY };
  const target = document.elementFromPoint(e.clientX, e.clientY);
  if (!target || target.hasAttribute('data-eagle-overlay')) return;
  showOverlay(target.getBoundingClientRect());
}

function onClick(e: MouseEvent): void {
  e.preventDefault();
  e.stopPropagation();
  e.stopImmediatePropagation();

  const target = document.elementFromPoint(e.clientX, e.clientY);
  if (!target || target.hasAttribute('data-eagle-overlay')) return;

  lastPointer = { x: e.clientX, y: e.clientY };
  lockElement(target);
}

function lockElement(el: Element): void {
  lockedElement = el;
  const domRect = el.getBoundingClientRect();
  lockedRect = {
    x: domRect.x,
    y: domRect.y,
    width: domRect.width,
    height: domRect.height,
  };
  showOverlay(domRect);

  chrome.runtime.sendMessage({
    type: 'CONTENT_STATE_CHANGED',
    state: 'locked',
    descriptor: extractDescriptor(el),
  });
}

function extractDescriptor(el: Element): ElementDescriptor {
  const domRect = el.getBoundingClientRect();
  return {
    tag: el.tagName.toLowerCase(),
    role: getRole(el),
    accessibleName: getAccessibleName(el),
    text: truncate(el.textContent, 500),
    selectorChain: buildSelector(el),
    rect: {
      x: domRect.x,
      y: domRect.y,
      width: domRect.width,
      height: domRect.height,
    },
    pointer: { ...lastPointer },
  };
}

function getRole(el: Element): string | null {
  const explicit = el.getAttribute('role');
  if (explicit) return explicit;

  const implicitRoles: Record<string, string> = {
    A: 'link',
    BUTTON: 'button',
    INPUT: 'textbox',
    SELECT: 'combobox',
    TEXTAREA: 'textbox',
    IMG: 'img',
    NAV: 'navigation',
    MAIN: 'main',
    HEADER: 'banner',
    FOOTER: 'contentinfo',
    ASIDE: 'complementary',
    FORM: 'form',
    TABLE: 'table',
    UL: 'list',
    OL: 'list',
    LI: 'listitem',
    H1: 'heading',
    H2: 'heading',
    H3: 'heading',
    H4: 'heading',
    H5: 'heading',
    H6: 'heading',
  };
  return implicitRoles[el.tagName] ?? null;
}

function getAccessibleName(el: Element): string | null {
  const labelledBy = el.getAttribute('aria-labelledby');
  if (labelledBy) {
    const parts = labelledBy
      .split(/\s+/)
      .map((id) => document.getElementById(id)?.textContent?.trim())
      .filter(Boolean);
    if (parts.length) return parts.join(' ');
  }

  const ariaLabel = el.getAttribute('aria-label');
  if (ariaLabel) return ariaLabel;

  if (el instanceof HTMLInputElement || el instanceof HTMLTextAreaElement || el instanceof HTMLSelectElement) {
    const labelEl = el.labels?.[0];
    if (labelEl) return labelEl.textContent?.trim() ?? null;
  }

  const alt = el.getAttribute('alt');
  if (alt) return alt;

  const title = el.getAttribute('title');
  if (title) return title;

  const text = el.textContent?.trim();
  if (text && text.length <= 80) return text;

  return null;
}

function truncate(s: string | null | undefined, max: number): string | null {
  if (!s) return null;
  const trimmed = s.trim();
  if (!trimmed) return null;
  return trimmed.length <= max ? trimmed : trimmed.slice(0, max) + '...';
}

function setInspectMode(enabled: boolean): void {
  if (enabled && !inspecting) {
    inspecting = true;
    lockedElement = null;
    lockedRect = null;
    document.addEventListener('mousemove', onMouseMove, true);
    document.addEventListener('click', onClick, true);
  } else if (!enabled && inspecting) {
    inspecting = false;
    lockedElement = null;
    lockedRect = null;
    document.removeEventListener('mousemove', onMouseMove, true);
    document.removeEventListener('click', onClick, true);
    removeOverlay();
  }
}

interface SceneData {
  rect: Rect | null;
  pointer: Point;
  viewportWidth: number;
  viewportHeight: number;
}

async function prepareCapture(): Promise<{ ok: boolean; scene: SceneData }> {
  hideOverlay();
  // Wait 2 animation frames for paint
  await new Promise<void>((resolve) =>
    requestAnimationFrame(() => requestAnimationFrame(() => resolve())),
  );

  return {
    ok: true,
    scene: {
      rect: lockedRect,
      pointer: lastPointer,
      viewportWidth: window.innerWidth,
      viewportHeight: window.innerHeight,
    },
  };
}

function restoreOverlay(): void {
  if (lockedElement) {
    showOverlay(lockedElement.getBoundingClientRect());
  }
}

function getCurrentSelection(): ElementDescriptor | null {
  if (!lockedElement) return null;
  return extractDescriptor(lockedElement);
}

chrome.runtime.onMessage.addListener((msg, _sender, sendResponse) => {
  switch (msg.type) {
    case 'SET_INSPECT_MODE':
      setInspectMode(msg.enabled);
      sendResponse({ ok: true });
      break;
    case 'PREPARE_CAPTURE':
      prepareCapture().then(sendResponse);
      return true;
    case 'CAPTURE_FINISHED':
      restoreOverlay();
      sendResponse({ ok: true });
      break;
    case 'GET_SELECTION':
      sendResponse({ ok: true, selection: getCurrentSelection() });
      break;
  }
});
