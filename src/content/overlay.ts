const OVERLAY_ATTR = 'data-eagle-overlay';

let overlayEl: HTMLElement | null = null;

export function showOverlay(rect: DOMRect): void {
  if (!overlayEl) {
    overlayEl = document.createElement('div');
    overlayEl.setAttribute(OVERLAY_ATTR, '');
    Object.assign(overlayEl.style, {
      position: 'fixed',
      pointerEvents: 'none',
      zIndex: '2147483647',
      background: 'rgba(59, 130, 246, 0.08)',
      border: '2px solid rgba(59, 130, 246, 0.6)',
      borderRadius: '2px',
      transition: 'all 0.05s ease-out',
    });
    document.documentElement.appendChild(overlayEl);
  }

  Object.assign(overlayEl.style, {
    top: `${rect.top}px`,
    left: `${rect.left}px`,
    width: `${rect.width}px`,
    height: `${rect.height}px`,
    display: 'block',
  });
}

export function hideOverlay(): void {
  if (overlayEl) {
    overlayEl.style.display = 'none';
  }
}

export function removeOverlay(): void {
  if (overlayEl) {
    overlayEl.remove();
    overlayEl = null;
  }
}
