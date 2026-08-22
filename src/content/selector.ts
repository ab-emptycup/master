/** Build a stable CSS selector for an element. */
export function buildSelector(el: Element): string[] {
  const chain: string[] = [];
  let current: Element | null = el;

  while (current && current !== document.documentElement) {
    const seg = selectorSegment(current);
    chain.unshift(seg);
    if (isUnique(seg)) break;
    current = current.parentElement;
  }

  return chain;
}

function selectorSegment(el: Element): string {
  if (el.id) return `#${CSS.escape(el.id)}`;

  const testId = el.getAttribute('data-testid');
  if (testId) return `[data-testid="${CSS.escape(testId)}"]`;

  const tag = el.tagName.toLowerCase();
  const stableClasses = Array.from(el.classList).filter(
    (c) => !/^(active|hover|focus|open|show|hidden|selected|disabled)$/i.test(c),
  );

  if (stableClasses.length > 0) {
    const sel = `${tag}.${stableClasses.map((c) => CSS.escape(c)).join('.')}`;
    if (isUniqueAmongSiblings(el, sel)) return sel;
  }

  const parent = el.parentElement;
  if (!parent) return tag;

  const siblings = Array.from(parent.children).filter(
    (s) => s.tagName === el.tagName,
  );
  if (siblings.length === 1) return tag;

  const idx = siblings.indexOf(el) + 1;
  return `${tag}:nth-of-type(${idx})`;
}

function isUnique(selector: string): boolean {
  return selector.startsWith('#') || selector.startsWith('[data-testid=');
}

function isUniqueAmongSiblings(el: Element, selector: string): boolean {
  const parent = el.parentElement;
  if (!parent) return true;
  try {
    return parent.querySelectorAll(`:scope > ${selector}`).length === 1;
  } catch {
    return false;
  }
}
